import asyncio
import io
import logging
import os
import random
import shutil
import string
import tempfile
from contextlib import suppress
from datetime import datetime, timezone
from gettext import gettext as _
from gzip import GzipFile
from pathlib import Path

from debian import deb822
from django.conf import settings
from django.core.files import File
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.utils import IntegrityError
from django.forms.models import model_to_dict

from pulpcore.plugin.models import (
    Artifact,
    ContentArtifact,
    PublishedArtifact,
    PublishedMetadata,
    RemoteArtifact,
    RepositoryVersion,
)
from pulpcore.plugin.util import get_domain

from pulp_deb.app.constants import (
    CHECKSUM_TYPE_MAP,
    LAYOUT_TYPES,
    NO_MD5_WARNING_MESSAGE,
    NULL_VALUE,
)
from pulp_deb.app.metadata import (
    excluded_package_metadata_fields as normalize_package_metadata_fields,
)
from pulp_deb.app.models import (
    AptPublication,
    AptReleaseSigningService,
    AptRepository,
    GenericContent,
    Package,
    PackageReleaseComponent,
    Release,
    ReleaseArchitecture,
    ReleaseComponent,
    SourcePackage,
    SourcePackageReleaseComponent,
    VerbatimPublication,
)
from pulp_deb.app.serializers import (
    DscFile822Serializer,
    Package822Serializer,
)

log = logging.getLogger(__name__)


def publish_verbatim(repository_version_pk):
    """
    Create a VerbatimPublication based on a RepositoryVersion.

    Args:
        repository_version_pk (str): Create a publication from this repository version.

    """
    repo_version = RepositoryVersion.objects.get(pk=repository_version_pk)

    log.info(
        _("Publishing (verbatim): repository={repo}, version={ver}").format(
            repo=repo_version.repository.name, ver=repo_version.number
        )
    )
    with tempfile.TemporaryDirectory("."):
        with VerbatimPublication.create(repo_version, pass_through=True) as publication:
            pass

    log.info(_("Publication (verbatim): {publication} created").format(publication=publication.pk))


def publish(
    repository_version_pk,
    simple,
    structured,
    checkpoint=False,
    signing_service_pk=None,
    publish_upstream_release_fields=None,
    layout=LAYOUT_TYPES.NESTED_ALPHABETICALLY,
    publish_legacy_release_files=False,
    excluded_package_metadata_fields=None,
):
    """
    Use provided publisher to create a Publication based on a RepositoryVersion.

    Args:
        repository_version_pk (str): Create a publication from this repository version.
        simple (bool): Create a simple publication with all packages contained in default/all.
        structured (bool): Create a structured publication with releases and components.
        checkpoint (bool): Whether to create a checkpoint publication.
        signing_service_pk (str): Use this SigningService to sign the Release files.
        layout (str): The layout determines the form the package urls take.
        publish_legacy_release_files (bool): publish legacy per architecture release files
        excluded_package_metadata_fields (list): Custom package metadata fields to omit from
            generated package indices.

    """

    if "md5" not in settings.ALLOWED_CONTENT_CHECKSUMS and settings.FORBIDDEN_CHECKSUM_WARNINGS:
        log.warning(_(NO_MD5_WARNING_MESSAGE))

    repo_version = RepositoryVersion.objects.get(pk=repository_version_pk)
    signing_service = (
        AptReleaseSigningService.objects.get(pk=signing_service_pk) if signing_service_pk else None
    )

    log.info(
        _(
            "Publishing: repository={repo}, version={ver}, simple={simple}, structured={structured}"
        ).format(  # noqa
            repo=repo_version.repository.name,
            ver=repo_version.number,
            simple=simple,
            structured=structured,
            publish_legacy_release_files=publish_legacy_release_files,
        )
    )
    with tempfile.TemporaryDirectory(".") as temp_dir:
        with AptPublication.create(
            repo_version, pass_through=False, checkpoint=checkpoint
        ) as publication:
            publication.simple = simple
            publication.structured = structured
            publication.signing_service = signing_service
            publication.publish_legacy_release_files = publish_legacy_release_files
            publication.layout = layout
            repository = AptRepository.objects.get(pk=repo_version.repository.pk)
            publication.excluded_package_metadata_fields = (
                excluded_package_metadata_fields
                if excluded_package_metadata_fields is not None
                else repository.excluded_package_metadata_fields
            )

            if simple:
                release = Release(
                    distribution="default",
                    codename="default",
                    origin="Pulp 3",
                )
                if repository.description:
                    release.description = repository.description

                component = "all"
                architectures = list(
                    Package.objects.filter(
                        pk__in=repo_version.content.order_by("-pulp_created"),
                    )
                    .distinct("architecture")
                    .values_list("architecture", flat=True)
                )
                if "all" not in architectures:
                    architectures.append("all")

                release_helper = _ReleaseHelper(
                    publication=publication,
                    release=release,
                    components=[component],
                    architectures=architectures,
                    temp_dir=temp_dir,
                    signing_service=repository.signing_service,
                    dep11_file_paths=[],
                )

                packages = Package.objects.filter(
                    pk__in=repo_version.content.order_by("-pulp_created")
                ).prefetch_related("contentartifact_set", "_artifacts")
                artifact_dict, remote_artifact_dict = _batch_fetch_artifacts(packages)
                release_helper.components[component].add_packages(
                    packages, artifact_dict, remote_artifact_dict
                )

                source_packages = SourcePackage.objects.filter(
                    pk__in=repo_version.content.order_by("-pulp_created"),
                )
                release_helper.components[component].add_source_packages(source_packages)

                dep11_files = GenericContent.objects.filter(
                    pk__in=repo_version.content.order_by("-pulp_created"),
                    relative_path__contains="/dep11/",
                )
                publish_dep11_metadata(dep11_files, release_helper, publication)

                release_helper.finish()

            if structured:
                release_components = ReleaseComponent.objects.filter(
                    pk__in=repo_version.content.order_by("-pulp_created")
                )

                distributions = list(
                    release_components.distinct("distribution").values_list(
                        "distribution", flat=True
                    )
                )
                has_structured_distribution = bool(distributions)

                if simple and "default" in distributions:
                    message = (
                        'Ignoring structured "default" distribution for publication that also '
                        "uses simple mode."
                    )
                    log.warning(_(message))
                    distributions.remove("default")

                release_helpers = []

                if not has_structured_distribution and not simple:
                    distribution = settings.STRUCTURED_EMPTY_REPO_DISTRIBUTION
                    components = [settings.STRUCTURED_EMPTY_REPO_COMPONENT]
                    architectures = list(settings.STRUCTURED_EMPTY_REPO_ARCHITECTURES)

                    if "all" not in architectures:
                        architectures.append("all")

                    codename = distribution.strip("/").split("/")[0]
                    release = Release(
                        distribution=distribution,
                        codename=codename,
                        suite=codename,
                        origin="Pulp 3",
                    )
                    if repository.description:
                        release.description = repository.description

                    signing_service = repository.release_signing_service(release)

                    release_helper = _ReleaseHelper(
                        publication=publication,
                        components=components,
                        architectures=architectures,
                        release=release,
                        temp_dir=temp_dir,
                        signing_service=signing_service,
                    )

                    release_helper.save_unsigned_metadata()
                    release_helpers.append(release_helper)

                else:
                    for distribution in distributions:
                        release_arch_qs = ReleaseArchitecture.objects.filter(
                            pk__in=repo_version.content.order_by("-pulp_created"),
                            distribution=distribution,
                        )
                        architectures = list(
                            release_arch_qs.distinct("architecture").values_list(
                                "architecture", flat=True
                            )
                        )
                        if "all" not in architectures:
                            architectures.append("all")

                        release = Release.objects.filter(
                            pk__in=repo_version.content.order_by("-pulp_created"),
                            distribution=distribution,
                        ).first()
                        publish_upstream = (
                            publish_upstream_release_fields
                            if publish_upstream_release_fields is not None
                            else repository.publish_upstream_release_fields
                        )
                        if not release:
                            codename = distribution.strip("/").split("/")[0]
                            release = Release(
                                distribution=distribution,
                                codename=codename,
                                suite=codename,
                                origin="Pulp 3",
                            )
                            if repository.description:
                                release.description = repository.description
                        elif not publish_upstream:
                            release = Release(
                                distribution=release.distribution,
                                codename=release.codename,
                                suite=release.suite,
                                origin="Pulp 3",
                                not_automatic=release.not_automatic,
                                but_automatic_upgrades=release.but_automatic_upgrades,
                            )
                            if repository.description:
                                release.description = repository.description

                        release_components_filtered = release_components.filter(
                            distribution=distribution
                        )
                        components = list(
                            release_components_filtered.distinct("component").values_list(
                                "component", flat=True
                            )
                        )

                        signing_service = repository.release_signing_service(release)

                        release_helper = _ReleaseHelper(
                            publication=publication,
                            components=components,
                            architectures=architectures,
                            release=release,
                            temp_dir=temp_dir,
                            signing_service=signing_service,
                            dep11_file_paths=[],
                        )

                        # TODO: do we need to check for sync_dep11 option?
                        # The problem is that if sync_dep11 is disable when syncing, publishing obviously won't
                        # include any dep11 files. But when they were synced in the past und sync_dep11 disabled afterwards
                        # dep11 files are still present and thus being published.
                        dep11_files = GenericContent.objects.filter(
                            pk__in=repo_version.content.order_by("-pulp_created"),
                            relative_path__contains="/dep11/",
                        )
                        publish_dep11_metadata(dep11_files, release_helper, publication)

                        package_release_components = PackageReleaseComponent.objects.filter(
                            pk__in=repo_version.content.order_by("-pulp_created"),
                            release_component__in=release_components_filtered,
                        ).select_related("release_component", "package")

                        source_package_release_components = (
                            SourcePackageReleaseComponent.objects.filter(
                                pk__in=repo_version.content.order_by("-pulp_created"),
                                release_component__in=release_components_filtered,
                            ).select_related("release_component", "source_package")
                        )

                        for component in components:
                            prcs_for_component = [
                                prc
                                for prc in package_release_components
                                if prc.release_component.component == component
                            ]
                            packages = Package.objects.filter(
                                pk__in=[prc.package.pk for prc in prcs_for_component]
                            ).prefetch_related("contentartifact_set", "_artifacts")
                            artifact_dict, remote_artifact_dict = _batch_fetch_artifacts(packages)

                            pkg_by_pk = {package.pk: package for package in packages}
                            package_pairs = [
                                (
                                    pkg_by_pk[prc.package.pk],
                                    prc.index_architecture
                                    or pkg_by_pk[prc.package.pk].architecture,
                                )
                                for prc in prcs_for_component
                                if prc.package.pk in pkg_by_pk
                            ]
                            release_helper.components[component].add_packages(
                                package_pairs,
                                artifact_dict,
                                remote_artifact_dict,
                            )

                            source_packages = [
                                drc.source_package
                                for drc in source_package_release_components
                                if drc.release_component.component == component
                            ]
                            release_helper.components[component].add_source_packages(
                                source_packages
                            )

                        release_helper.save_unsigned_metadata()
                        release_helpers.append(release_helper)

                asyncio.run(_concurrently_sign_metadata(release_helpers))
                for release_helper in release_helpers:
                    release_helper.save_signed_metadata()

    log.info(_("Publication: {publication} created").format(publication=publication.pk))


async def _concurrently_sign_metadata(release_helpers):
    await asyncio.gather(*[x.sign_metadata() for x in release_helpers])


class _ComponentHelper:
    def __init__(self, parent, component):
        self.parent = parent
        self.component = component
        self.plain_component = os.path.basename(component)
        self.package_index_files = {}
        self.source_index_file_info = None
        self.release_file_paths = {}

        for architecture in self.parent.architectures:
            package_index_path = os.path.join(
                "dists",
                self.parent.dists_subfolder,
                self.plain_component,
                "binary-{}".format(architecture),
                "Packages",
            )
            os.makedirs(os.path.dirname(package_index_path), exist_ok=True)
            self.package_index_files[architecture] = (
                open(package_index_path, "wb"),
                package_index_path,
            )

            if self.parent.publication.publish_legacy_release_files:
                self.release_file_paths[architecture] = _write_legacy_release_file(
                    self, architecture
                )

        # Source indicies file
        source_index_path = os.path.join(
            "dists",
            self.parent.distribution.strip("/"),
            self.plain_component,
            "source",
            "Sources",
        )
        os.makedirs(os.path.dirname(source_index_path), exist_ok=True)
        self.source_index_file_info = (
            open(source_index_path, "wb"),
            source_index_path,
        )

        # DEP11 directory
        self.dep11_dir = os.path.join(
            "dists", self.parent.dists_subfolder, self.plain_component, "dep11"
        )
        os.makedirs(self.dep11_dir, exist_ok=True)

    def add_packages(self, package_pairs, artifact_dict, remote_artifact_dict):
        published_artifacts = []

        normalized_pairs = []
        for item in package_pairs:
            if isinstance(item, tuple):
                package, index_arch = item
            else:
                package = item
                index_arch = package.architecture
            normalized_pairs.append((package, index_arch))

        packages = [p for (p, _idx) in normalized_pairs]

        content_artifacts = {
            package.pk: list(package.contentartifact_set.all()) for package in packages
        }
        layout = self.parent.publication.layout
        excluded_fields = normalize_package_metadata_fields(
            self.parent.publication.excluded_package_metadata_fields
        )
        seen_published_artifacts = set()
        seen_package_index_entries = set()

        for package, index_arch in normalized_pairs:
            content_artifact = content_artifacts.get(package.pk, [None])[0]
            if content_artifact is None:
                continue
            upstream_basename = os.path.basename(content_artifact.relative_path)
            primary_relpath = package.filename(
                self.component, layout=layout, basename_override=upstream_basename
            )
            published_artifact_key = (content_artifact.pk, primary_relpath)
            if published_artifact_key not in seen_published_artifacts:
                seen_published_artifacts.add(published_artifact_key)
                published_artifacts.append(
                    PublishedArtifact(
                        relative_path=primary_relpath,
                        publication=self.parent.publication,
                        content_artifact=content_artifact,
                    )
                )

            # In the NESTED_BY_BOTH layout, we want to _also_ publish the package under the
            # alphabetical path but _not_ reference it in the repo metadata.
            if layout == LAYOUT_TYPES.NESTED_BY_BOTH:
                alt_relpath = package.filename(
                    self.component,
                    layout=LAYOUT_TYPES.NESTED_ALPHABETICALLY,
                    basename_override=upstream_basename,
                )
                alt_published_artifact_key = (content_artifact.pk, alt_relpath)
                if alt_published_artifact_key not in seen_published_artifacts:
                    seen_published_artifacts.add(alt_published_artifact_key)
                    published_artifacts.append(
                        PublishedArtifact(
                            relative_path=alt_relpath,
                            publication=self.parent.publication,
                            content_artifact=content_artifact,
                        )
                    )

            metadata_arch = "all" if package.architecture == "all" else index_arch
            package_index_entry = (package.pk, metadata_arch)
            if package_index_entry in seen_package_index_entries:
                continue
            seen_package_index_entries.add(package_index_entry)

            package_serializer = Package822Serializer(package, context={"request": None})
            try:
                package_serializer.to822(
                    self.component,
                    artifact_dict,
                    remote_artifact_dict,
                    layout=layout,
                    basename_override=upstream_basename,
                    excluded_package_metadata_fields=excluded_fields,
                ).dump(self.package_index_files[metadata_arch][0])
            except KeyError:
                log.warning(
                    "Published package '%s' with index architecture '%s' was not added to "
                    "component '%s' in distribution '%s' because it lacks this architecture!",
                    getattr(package, "relative_path", None) or getattr(package, "pk", None),
                    metadata_arch,
                    self.component,
                    self.parent.distribution,
                )
            else:
                self.package_index_files[metadata_arch][0].write(b"\n")

        with transaction.atomic():
            if published_artifacts:
                PublishedArtifact.objects.bulk_create(published_artifacts, ignore_conflicts=True)

    # Publish DSC file and setup to create Sources Indices file
    def add_source_packages(self, source_packages):
        published_artifacts = []
        source_package_data = []

        for source_package in source_packages:
            with suppress(IntegrityError):
                artifact_set = source_package.contentartifact_set.all()
                for content_artifact in artifact_set:
                    published_artifact = PublishedArtifact(
                        relative_path=source_package.derived_path(
                            os.path.basename(content_artifact.relative_path), self.component
                        ),
                        publication=self.parent.publication,
                        content_artifact=content_artifact,
                    )
                    published_artifacts.append(published_artifact)
                source_package_data.append(source_package)

        with transaction.atomic():
            if published_artifacts:
                PublishedArtifact.objects.bulk_create(published_artifacts, ignore_conflicts=True)

        for source_package in source_package_data:
            dsc_file_822_serializer = DscFile822Serializer(
                source_package, context={"request": None}
            )
            dsc_file_822_serializer.to822(self.component, paragraph=True).dump(
                self.source_index_file_info[0]
            )
            self.source_index_file_info[0].write(b"\n")

    def finish(self):
        # Publish Packages files
        for package_index_file, package_index_path in self.package_index_files.values():
            package_index_file.close()
            gz_package_index_path = _zip_file(package_index_path)
            package_index = PublishedMetadata.create_from_file(
                publication=self.parent.publication, file=File(open(package_index_path, "rb"))
            )
            package_index.save()
            gz_package_index = PublishedMetadata.create_from_file(
                publication=self.parent.publication, file=File(open(gz_package_index_path, "rb"))
            )
            gz_package_index.save()

            # Generating metadata files using checksum
            if settings.APT_BY_HASH:
                self.generate_by_hash(
                    package_index_path, package_index, gz_package_index_path, gz_package_index
                )

            self.parent.add_metadata(package_index)
            self.parent.add_metadata(gz_package_index)
        # Publish Sources Indices file
        if self.source_index_file_info is not None:
            source_index_file, source_index_path = self.source_index_file_info
            source_index_file.close()
            gz_source_index_path = _zip_file(source_index_path)
            source_index = PublishedMetadata.create_from_file(
                publication=self.parent.publication, file=File(open(source_index_path, "rb"))
            )
            source_index.save()
            gz_source_index = PublishedMetadata.create_from_file(
                publication=self.parent.publication, file=File(open(gz_source_index_path, "rb"))
            )
            gz_source_index.save()

            # Generating metadata files using checksum
            if settings.APT_BY_HASH:
                self.generate_by_hash(
                    source_index_path, source_index, gz_source_index_path, gz_source_index
                )

            self.parent.add_metadata(source_index)
            self.parent.add_metadata(gz_source_index)

        # Publish per-component/architecture Release files
        for release_path in self.release_file_paths.values():
            release = PublishedMetadata.create_from_file(
                publication=self.parent.publication, file=File(open(release_path, "rb"))
            )
            self.parent.add_metadata(release)

    def generate_by_hash(self, index_path, index, gz_index_path, gz_index):
        for path, index in (
            (index_path, index),
            (gz_index_path, gz_index),
        ):
            for checksum in settings.ALLOWED_CONTENT_CHECKSUMS:
                if checksum in CHECKSUM_TYPE_MAP:
                    hashed_index_path = _fetch_file_checksum(path, index, checksum)
                    hashed_index = PublishedMetadata.create_from_file(
                        publication=self.parent.publication,
                        file=File(open(path, "rb")),
                        relative_path=hashed_index_path,
                    )
                    hashed_index.save()


class _ReleaseHelper:
    def __init__(
        self,
        publication,
        components,
        architectures,
        release,
        temp_dir,
        signing_service=None,
        dep11_file_paths=None,
    ):
        self._release = release
        self.publication = publication
        self.temp_env = {"PULP_TEMP_WORKING_DIR": _create_random_directory(temp_dir)}
        self.distribution = distribution = release.distribution
        self.dists_subfolder = distribution.strip("/") if distribution != "/" else "flat-repo"
        if distribution[-1] == "/":
            message = "Using dists subfolder '{}' for structured publish of originally flat repo!"
            log.info(_(message).format(self.dists_subfolder))
        # Note: The order in which fields are added to self.release is retained in the
        # published Release file. As a "nice to have" for human readers, we try to use
        # the same order of fields that official Debian repositories use.
        self.release = deb822.Release()
        if release.origin != NULL_VALUE:
            self.release["Origin"] = release.origin
        if release.label != NULL_VALUE:
            self.release["Label"] = release.label
        if release.suite:
            self.release["Suite"] = release.suite
        if release.version != NULL_VALUE:
            self.release["Version"] = release.version
        if not release.codename:
            release.codename = distribution.split("/")[0] if distribution != "/" else "flat-repo"
        self.release["Codename"] = release.codename
        self.release["Date"] = datetime.now(tz=timezone.utc).strftime("%a, %d %b %Y %H:%M:%S %z")
        if release.not_automatic != NULL_VALUE:
            self.release["NotAutomatic"] = release.not_automatic
        if release.but_automatic_upgrades != NULL_VALUE:
            self.release["ButAutomaticUpgrades"] = release.but_automatic_upgrades
        self.release["Architectures"] = " ".join(architectures)
        self.release["Components"] = ""  # Will be set later
        if release.description != NULL_VALUE:
            self.release["Description"] = release.description
        self.release["Acquire-By-Hash"] = "yes" if settings.APT_BY_HASH else "no"

        for checksum_type, deb_field in CHECKSUM_TYPE_MAP.items():
            if checksum_type in settings.ALLOWED_CONTENT_CHECKSUMS:
                self.release[deb_field] = []

        self.architectures = architectures
        self.components = {component: _ComponentHelper(self, component) for component in components}
        self.signing_service = publication.signing_service or signing_service
        self.dep11_file_paths = dep11_file_paths

    def add_metadata(self, metadata):
        artifact = metadata._artifacts.get()
        release_file_folder = os.path.join("dists", self.dists_subfolder)
        release_file_relative_path = os.path.relpath(metadata.relative_path, release_file_folder)

        for checksum_type, deb_field in CHECKSUM_TYPE_MAP.items():
            if checksum_type in settings.ALLOWED_CONTENT_CHECKSUMS:
                self.release[deb_field].append(
                    {
                        deb_field.lower(): model_to_dict(artifact)[checksum_type],
                        "size": artifact.size,
                        "name": release_file_relative_path,
                    }
                )

    def finish(self):
        """
        You must *either* call finish (as the simple publications still do), or you must call
        save_unsigned_metadata, sign_metadata, and save_signed_metadata, in order. The benefit of
        doing it the other way is that you can sign the metadata for all releases concurrently.
        """
        self.save_unsigned_metadata()
        asyncio.run(self.sign_metadata())
        self.save_signed_metadata()

    def save_unsigned_metadata(self):
        # Publish Packages files
        for component in self.components.values():
            component.finish()
        # Publish Release file
        self.release["Components"] = " ".join(self.components.keys())
        self.release_dir = os.path.join("dists", self.dists_subfolder)
        os.makedirs(self.release_dir, exist_ok=True)
        self.release_path = os.path.join(self.release_dir, "Release")
        with open(self.release_path, "wb") as release_file:
            self.release.dump(release_file)
        release_metadata = PublishedMetadata.create_from_file(
            publication=self.publication,
            file=File(open(self.release_path, "rb")),
        )
        release_metadata.save()

    async def sign_metadata(self):
        self.signed = {"signatures": {}}
        if self.signing_service:
            self.signed = await self.signing_service.asign(
                self.release_path, env_vars=self.temp_env
            )

    def save_signed_metadata(self):
        for signature_file in self.signed["signatures"].values():
            file_name = os.path.basename(signature_file)
            relative_path = os.path.join(self.release_dir, file_name)
            metadata = PublishedMetadata.create_from_file(
                publication=self.publication,
                file=File(open(signature_file, "rb")),
                relative_path=relative_path,
            )
            metadata.save()


def _zip_file(file_path):
    gz_file_path = file_path + ".gz"
    with open(file_path, "rb") as f_in:
        with GzipFile(gz_file_path, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
    return gz_file_path


def _fetch_file_checksum(file_path, index, checksum):
    digest = getattr(index.contentartifact_set.first().artifact, checksum)
    checksum_type = CHECKSUM_TYPE_MAP[checksum]
    hashed_path = Path(file_path).parents[0] / "by-hash" / checksum_type / digest
    return hashed_path


def _batch_fetch_artifacts(packages):
    sha256_values = [package.sha256 for package in packages if package.sha256]
    artifacts = Artifact.objects.filter(sha256__in=sha256_values, pulp_domain=get_domain())
    artifact_dict = {artifact.sha256: artifact for artifact in artifacts}

    remote_artifacts = RemoteArtifact.objects.filter(
        sha256__in=sha256_values, pulp_domain=get_domain()
    )
    remote_artifact_dict = {artifact.sha256: artifact for artifact in remote_artifacts}

    return artifact_dict, remote_artifact_dict


def _create_random_directory(path):
    dir_name = "".join(random.choices(string.ascii_letters + string.digits, k=10))
    dir_path = path + "/" + dir_name
    os.makedirs(dir_path, exist_ok=True)
    return dir_path


def _write_legacy_release_file(component, arch):
    """
    Add legacy per-architecture release files
    https://wiki.debian.org/DebianRepository/Format#Legacy_per-component-and-architecture_Release_files
    :param component: ComponentHelper instance this belongs to.
    :param arch: target architecture
    :return: relative path of the release file
    """

    rel = deb822.Release()

    parent_release = component.parent.release
    rel["Archive"] = parent_release.get("Suite", parent_release["Codename"])
    rel["Origin"] = parent_release.get("Origin", "Pulp 3")
    rel["Label"] = parent_release.get("Label", "Pulp 3")
    if settings.APT_BY_HASH:
        rel["Acquire-By-Hash"] = settings.APT_BY_HASH
    rel["Component"] = component.plain_component
    rel["Architecture"] = arch

    rel_path = os.path.join(
        "dists",
        component.parent.dists_subfolder,
        component.plain_component,
        f"binary-{arch}",
        "Release",
    )
    os.makedirs(os.path.dirname(rel_path), exist_ok=True)
    with open(rel_path, "wb") as fh:
        rel.dump(fh)
    return rel_path


def publish_dep11_metadata(dep11_files, release_helper, publication):
    for dep11_file in dep11_files:
        release_helper.dep11_file_paths.append(dep11_file.relative_path)
        # make sure that there actually are artifacts for dep11 files
        try:
            content_artifact = ContentArtifact.objects.get(content_id=dep11_file.content_ptr_id)
        except Exception as e:
            log.warning(f"DEP11: artifact not found for {dep11_file}: {e}, skipping")
            continue

        if not content_artifact or not content_artifact.artifact:
            log.warning(f"No local artifact found for {dep11_file}, skipping")

        with content_artifact.artifact.file.open("rb") as artifact_file:
            dep11_metadata = PublishedMetadata.create_from_file(
                publication=publication,
                file=File(artifact_file),
                relative_path=dep11_file.relative_path,
            )

            # this is a "hack" because we need a mention of the
            # uncompressed files in the Release file,
            # for Appstream / dep11 apps to find them
            # We normally don't care about the artifact of the
            # uncompressed files but every logic like
            # sync and publish relies on the availability of an artifact
            # We also need to decompress those files to avoid hash mismatch errors
            rel_path = Path(dep11_file.relative_path)
            if "CID-Index" not in rel_path.name and rel_path.suffix == ".gz":
                uncomp_rel_path = str(rel_path.with_suffix(""))
                buf = io.BytesIO()
                with GzipFile(fileobj=artifact_file, mode="rb") as gz_in:
                    buf.write(gz_in.read())
                buf.seek(0)

                dep11_metadata_uncompressed = PublishedMetadata.create_from_file(
                    publication=publication,
                    file=ContentFile(buf.getvalue(), name=Path(uncomp_rel_path).name),
                    relative_path=uncomp_rel_path,
                )
                release_helper.add_metadata(dep11_metadata_uncompressed)

        release_helper.add_metadata(dep11_metadata)
