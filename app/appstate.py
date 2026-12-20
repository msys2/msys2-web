# Copyright 2016-2020 Christoph Reiter
# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
import uuid
import time
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, UTC
from enum import Enum
from functools import cmp_to_key, cached_property
from urllib.parse import quote_plus, quote
from typing import NamedTuple, Any
from collections.abc import Generator, Iterable, Sequence
from pydantic import BaseModel
from dataclasses import dataclass, field
from packageurl import PackageURL

from .appconfig import REPOSITORIES
from .utils import (
    vercmp,
    version_is_newer_than,
    extract_upstream_version,
    split_depends,
    split_optdepends,
)
from .pkgextra import PackageReferences, PkgExtra, PkgExtraEntry


PackageKey = tuple[str, str, str, str, str]
type PackageMatch = tuple[Source, Package]


class ExtId(NamedTuple):
    id: str
    """Internal ID"""

    name: str
    """Display name of the external system"""

    fallback_only: bool
    """Only use this as a fallback if no other match is found"""

    guess_name: bool
    """Guess the external package name, if none is explicitely specified"""

    def get_key_from_references(self, references: PackageReferences) -> str | None:
        """Given the references, return the key for the external system, if available"""

        if self.id in references:
            for entry in references[self.id]:
                if entry is not None:
                    return entry
        return None


class ExtInfo(NamedTuple):
    name: str
    version: str | None
    date: int
    url: str
    other_urls: dict[str, str]


class PackagerInfo(NamedTuple):
    name: str
    email: str | None


def parse_packager(text: str, _re: Any = re.compile("(.*?)<(.*?)>")) -> PackagerInfo:
    match = _re.fullmatch(text)
    if match is None:
        return PackagerInfo(text.strip(), None)
    else:
        name, email = match.groups()
        return PackagerInfo(name.strip(), email.strip())


class DepType(Enum):
    NORMAL = 0
    MAKE = 1
    OPTIONAL = 2
    CHECK = 3


def get_repositories() -> list[Repository]:
    l = []
    for data in REPOSITORIES:
        l.append(Repository(*data))
    return l


def _build_reverse_dependencies(
    sources: dict[str, Source],
) -> dict[Package, dict[Package, set[DepType]]]:
    dependents_by_name: dict[str, dict[Package, set[DepType]]] = defaultdict(dict)
    packages = [p for source in sources.values() for p in source.packages.values()]
    for package in packages:
        for deps, dep_type in (
            (package.depends, DepType.NORMAL),
            (package.makedepends, DepType.MAKE),
            (package.optdepends, DepType.OPTIONAL),
            (package.checkdepends, DepType.CHECK),
        ):
            for name in deps:
                dependents_by_name[name].setdefault(package, set()).add(dep_type)

    reverse_dependencies: dict[Package, dict[Package, set[DepType]]] = {}
    for package in packages:
        merged: dict[Package, set[DepType]] = {}
        for name in (package.name, *package.provides):
            for dependent, types in dependents_by_name.get(name, {}).items():
                merged.setdefault(dependent, set()).update(types)
        if merged:
            reverse_dependencies[package] = merged
    return reverse_dependencies


def get_removable_packages(recursive: bool = False) -> list[Package]:
    state = get_state()
    packages = [
        p
        for s in state.sources.values()
        for p in s.packages.values()
        if p.name not in state.sourceinfos
    ]
    removable = set(packages)
    if recursive:
        while True:
            safe = {
                p for p in removable if all(rp in removable for rp in state.reverse_dependencies(p))
            }
            if safe == removable:
                break
            removable = safe
    else:
        removable = {p for p in packages if not state.reverse_dependencies(p)}
    return [p for p in packages if p in removable]


def get_realname_variants(s: Source) -> Iterable[str]:
    """Returns a generator of potential names used by external systems, highest priority first"""

    yield s.realname
    yield s.realname.lower()

    package_variants = [p.realname for p in s.packages.values()]
    yield from sorted(package_variants)

    # fallback to the provide names
    provides_variants: list[str] = []
    for p in s.packages.values():
        provides_variants.extend(p.realprovides.keys())
    yield from sorted(provides_variants)


def cleanup_files(files: list[str]) -> list[str]:
    """Remove redundant directory paths and root them"""

    last = None
    result = []
    for path in sorted(files, reverse=True):
        if last is not None:
            if path.endswith("/") and last.startswith(path):
                continue
        result.append("/" + path)
        last = path
    return result[::-1]


def get_base_group_name(p: Package, group_name: str) -> str:
    """Given a package and a group it is part of, return the base group name the groups is part of"""

    if group_name.startswith(p.package_prefix):
        return p.base_prefix + group_name[len(p.package_prefix) :]
    return group_name


class Repository:
    def __init__(
        self,
        name: str,
        variant: str,
        package_prefix: str,
        base_prefix: str,
        url: str,
        download_url: str,
        src_url: str,
    ):
        self.name = name
        self.variant = variant
        self.package_prefix = package_prefix
        self.base_prefix = base_prefix
        self.url = url
        self.download_url = download_url
        self.src_url = src_url

    @property
    def db_url(self) -> str:
        return self.url.rstrip("/") + "/" + self.name + ".db"

    @property
    def files_url(self) -> str:
        return self.url.rstrip("/") + "/" + self.name + ".files"


class BuildStatusBuild(BaseModel):
    desc: str | None
    status: str
    urls: dict[str, str]


class BuildStatusPackage(BaseModel):
    name: str
    version: str
    builds: dict[str, BuildStatusBuild]


class BuildStatus(BaseModel):
    packages: list[BuildStatusPackage] = []
    cycles: list[tuple[str, str]] = []
    jobs: list[dict[str, str]] = []


class Severity(Enum):
    UNKNOWN = "unknown"
    NONE = "none"
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    def __str__(self) -> str:
        return self.value

    @property
    def sort_key(self) -> int:
        return list(Severity).index(self)


@dataclass
class Vulnerability:
    id: str
    url: str
    severity: Severity
    ignored: bool = False
    unaffected_versions: list[str] = field(default_factory=list)

    @property
    def sort_key(self) -> tuple[bool, int, str, str]:
        return (not self.ignored, self.severity.sort_key, self.id, self.url)


class AppState:
    def __init__(self) -> None:
        self._update_etag()

        self._etag = ""
        self.ready = False
        self._last_update = 0.0
        self._sources: dict[str, Source] = {}
        self._packages_by_name: dict[str, list[PackageMatch]] = {}
        self._packages_by_provide: dict[str, list[PackageMatch]] = {}
        self._packages_by_group: dict[str, tuple[Package, ...]] = {}
        self._groups_by_base: dict[str, tuple[str, ...]] = {}
        self._reverse_dependencies: dict[Package, dict[Package, set[DepType]]] = {}
        self._sourceinfos: dict[str, SrcInfoPackage] = {}
        self._pkgextra: PkgExtra = PkgExtra(packages={})
        self._ext_infos: dict[ExtId, dict[str, ExtInfo]] = {}
        self._build_status: BuildStatus = BuildStatus()
        self._vulnerabilities: dict[str, list[Vulnerability]] = {}
        self._update_etag()

    def _update_etag(self) -> None:
        self._etag = str(uuid.uuid4())
        self._last_update = time.time()

    @property
    def last_update(self) -> float:
        return self._last_update

    @property
    def etag(self) -> str:
        return self._etag

    @property
    def sources(self) -> dict[str, Source]:
        return self._sources

    @sources.setter
    def sources(self, sources: dict[str, Source]) -> None:
        by_name: defaultdict[str, list[PackageMatch]] = defaultdict(list)
        by_provide: defaultdict[str, list[PackageMatch]] = defaultdict(list)
        by_group: defaultdict[str, list[Package]] = defaultdict(list)
        groups_by_base: defaultdict[str, dict[str, None]] = defaultdict(dict)
        for source in sources.values():
            for _, package in sorted(source.packages.items()):
                entry = (source, package)
                by_name[package.name].append(entry)
                for name in package.provides:
                    by_provide[name].append(entry)
                for group in dict.fromkeys(package.groups):
                    by_group[group].append(package)
                    base = get_base_group_name(package, group)
                    groups_by_base[base][group] = None

        reverse_dependencies = _build_reverse_dependencies(sources)
        self._sources = sources
        self._packages_by_name = by_name
        self._packages_by_provide = by_provide
        self._packages_by_group = {group: tuple(packages) for group, packages in by_group.items()}
        self._groups_by_base = {base: tuple(groups) for base, groups in groups_by_base.items()}
        self._reverse_dependencies = reverse_dependencies
        self._update_etag()

    def repo_stats(self) -> dict[tuple[str, str], tuple[int, int, int]]:
        """Summarize the binary packages in the current sources.

        Keys are (repo name, repo variant). Values are (package count,
        download bytes, installed bytes). Empty configured repos have zero totals.
        """
        totals = {(repo.name, repo.variant): (0, 0, 0) for repo in get_repositories()}
        for source in self.sources.values():
            for package in source.packages.values():
                key = (package.repo, package.repo_variant)
                count, download_size, installed_size = totals.get(key, (0, 0, 0))
                totals[key] = (
                    count + 1,
                    download_size + int(package.csize),
                    installed_size + int(package.isize),
                )
        return totals

    def packages_in_group(self, name: str) -> Sequence[Package]:
        return self._packages_by_group.get(name, ())

    def package_group_counts(self) -> dict[str, int]:
        return {group: len(packages) for group, packages in self._packages_by_group.items()}

    def groups_in_base_group(self, name: str) -> Sequence[str]:
        return self._groups_by_base.get(name, ())

    def base_group_counts(self) -> dict[str, int]:
        return {base: len(groups) for base, groups in self._groups_by_base.items()}

    def has_package(self, name: str) -> bool:
        """Check for an exact binary package name, not a virtual provider."""
        return name in self._packages_by_name

    def packages_named(self, name: str) -> Sequence[PackageMatch]:
        """Return exact binary package matches across all repos."""
        return self._packages_by_name.get(name, ())

    def reverse_dependencies(self, package: Package) -> dict[Package, set[DepType]]:
        return self._reverse_dependencies.get(package, {})

    def providers_for(self, name: str) -> set[Package]:
        return {package for _, package in self._packages_by_provide.get(name, ())}

    def lookup_package(
        self, name: str, *, repo: str | None = None, variant: str | None = None
    ) -> tuple[list[PackageMatch], list[PackageMatch]]:
        """Return exact matches, or virtual providers if no exact match fits the filters."""

        def matching(entries: Sequence[PackageMatch]) -> list[PackageMatch]:
            return [
                (source, package)
                for source, package in entries
                if (not repo or package.repo == repo)
                and (not variant or package.repo_variant == variant)
            ]

        packages = matching(self.packages_named(name))
        if packages:
            return packages, []
        return [], matching(self._packages_by_provide.get(name, ()))

    @property
    def sourceinfos(self) -> dict[str, SrcInfoPackage]:
        return self._sourceinfos

    @sourceinfos.setter
    def sourceinfos(self, sourceinfos: dict[str, SrcInfoPackage]) -> None:
        self._sourceinfos = sourceinfos
        self._update_etag()

    @property
    def pkgextra(self) -> PkgExtra:
        return self._pkgextra

    @pkgextra.setter
    def pkgextra(self, pkgextra: PkgExtra) -> None:
        self._pkgextra = pkgextra
        self._update_etag()

    @property
    def ext_info_ids(self) -> list[ExtId]:
        return list(self._ext_infos.keys())

    def get_ext_infos(self, id: ExtId) -> dict[str, ExtInfo]:
        return self._ext_infos.get(id, {})

    def set_ext_infos(self, id: ExtId, info: dict[str, ExtInfo]) -> None:
        # Snapshots share the existing data until the updater replaces it.
        self._ext_infos = {**self._ext_infos, id: info}
        self._update_etag()

    @property
    def build_status(self) -> BuildStatus:
        return self._build_status

    @build_status.setter
    def build_status(self, build_status: BuildStatus) -> None:
        self._build_status = build_status
        self._update_etag()

    @property
    def vulnerabilities(self) -> dict[str, list[Vulnerability]]:
        return self._vulnerabilities

    @vulnerabilities.setter
    def vulnerabilities(self, vulnerabilities: dict[str, list[Vulnerability]]) -> None:
        self._vulnerabilities = vulnerabilities
        self._update_etag()


class Package:
    def __init__(
        self,
        builddate: str,
        csize: str,
        depends: list[str],
        filename: str,
        files: list[str],
        isize: str,
        makedepends: list[str],
        md5sum: str | None,
        name: str,
        pgpsig: str | None,
        sha256sum: str,
        arch: str,
        base_url: str,
        repo: str,
        repo_variant: str,
        package_prefix: str,
        base_prefix: str,
        provides: list[str],
        conflicts: list[str],
        replaces: list[str],
        version: str,
        base: str,
        desc: str,
        groups: list[str],
        licenses: list[str],
        optdepends: list[str],
        checkdepends: list[str],
        url: str,
        packager: str,
    ) -> None:
        self.builddate = int(builddate)
        self.csize = csize
        self.url = url
        self.depends = split_depends(depends)
        self.checkdepends = split_depends(checkdepends)
        self.filename = filename
        self.file_listing = "\n".join(cleanup_files(files))
        self.isize = isize
        self.makedepends = split_depends(makedepends)
        self.md5sum = md5sum
        self.name = name
        self.sha256sum = sha256sum
        self.arch = arch
        self.fileurl = base_url + "/" + quote(self.filename)
        self.repo = repo
        self.repo_variant = repo_variant
        self.package_prefix = package_prefix
        self.base_prefix = base_prefix
        self.provides = split_depends(provides)
        self.conflicts = split_depends(conflicts)
        self.replaces = split_depends(replaces)
        self.version = version
        self.base = base
        self.desc = desc
        self.groups = groups
        self.licenses = licenses
        self.optdepends = split_optdepends(optdepends)
        self.packager = parse_packager(packager)

    def __repr__(self) -> str:
        return f"Package({self.fileurl})"

    @property
    def rdepends(self) -> dict[Package, set[DepType]]:
        return get_state().reverse_dependencies(self)

    @property
    def provided_by(self) -> set[Package]:
        return get_state().providers_for(self.name)

    @property
    def pkgextra(self) -> PkgExtraEntry:
        packages = get_state().pkgextra.packages
        if self.base in packages:
            return packages[self.base]
        return PkgExtraEntry()

    @property
    def urls(self) -> list[tuple[str, str]]:
        """Returns a list of (name, url) tuples for the various URLs of the package"""

        extra = self.pkgextra
        urls = []
        # homepage from the PKGBUILD, everything else from the extra metadata
        urls.append(("Homepage", self.url))
        if extra.changelog_url is not None:
            urls.append(("Changelog", extra.changelog_url))
        if extra.repository_url is not None:
            urls.append(("Repository", extra.repository_url))
        if extra.issue_tracker_url is not None:
            urls.append(("Issue tracker", extra.issue_tracker_url))
        if extra.documentation_url is not None:
            urls.append(("Documentation", extra.documentation_url))
        if extra.pgp_keys_url is not None:
            urls.append(("PGP keys", extra.pgp_keys_url))
        return urls

    @cached_property
    def realprovides(self) -> dict[str, set[str]]:
        prov = {}
        for key, infos in self.provides.items():
            if key.startswith(self.package_prefix):
                key = key[len(self.package_prefix) :]
            prov[key] = infos
        return prov

    @cached_property
    def realname(self) -> str:
        if self.name.startswith(self.package_prefix):
            return self.name[len(self.package_prefix) :]
        return self.name

    @property
    def git_version(self) -> str:
        state = get_state()
        if self.name in state.sourceinfos:
            return state.sourceinfos[self.name].build_version
        return ""

    @property
    def repo_url(self) -> str:
        state = get_state()
        if self.name in state.sourceinfos:
            return state.sourceinfos[self.name].repo_url
        for repo in get_repositories():
            if repo.name == self.repo:
                return repo.src_url
        return ""

    @property
    def repo_path(self) -> str:
        state = get_state()
        if self.name in state.sourceinfos:
            return state.sourceinfos[self.name].repo_path
        return self.base

    @property
    def history_url(self) -> str:
        return self.repo_url + ("/commits/master/" + quote(self.repo_path))

    @property
    def source_url(self) -> str:
        return self.repo_url + ("/tree/master/" + quote(self.repo_path))

    @property
    def source_only_tarball_url(self) -> str:
        # assume the extension is the same as the package
        ext_type = self.fileurl.rsplit(".", 1)[-1]
        filename = f"{self.base}-{self.version}.src.tar.{ext_type}"
        return self.fileurl.rsplit("/", 2)[0] + "/sources/" + quote(filename)

    @property
    def key(self) -> PackageKey:
        return (self.repo, self.repo_variant, self.name, self.arch, self.fileurl)

    @classmethod
    def from_desc(
        cls: type[Package], d: dict[str, list[str]], base: str, repo: Repository
    ) -> Package:
        return cls(
            d["%BUILDDATE%"][0],
            d["%CSIZE%"][0],
            d.get("%DEPENDS%", []),
            d["%FILENAME%"][0],
            d.get("%FILES%", []),
            d["%ISIZE%"][0],
            d.get("%MAKEDEPENDS%", []),
            d.get("%MD5SUM%", [None])[0],
            d["%NAME%"][0],
            d.get("%PGPSIG%", [None])[0],
            d["%SHA256SUM%"][0],
            d["%ARCH%"][0],
            repo.download_url,
            repo.name,
            repo.variant,
            repo.package_prefix,
            repo.base_prefix,
            d.get("%PROVIDES%", []),
            d.get("%CONFLICTS%", []),
            d.get("%REPLACES%", []),
            d["%VERSION%"][0],
            base,
            d.get("%DESC%", [""])[0],
            d.get("%GROUPS%", []),
            d.get("%LICENSE%", []),
            d.get("%OPTDEPENDS%", []),
            d.get("%CHECKDEPENDS%", []),
            d.get("%URL%", [""])[0],
            d.get("%PACKAGER%", [""])[0],
        )


class Source:
    def __init__(self, name: str):
        self.name = name
        self.packages: dict[PackageKey, Package] = {}

    @property
    def desc(self) -> str:
        state = get_state()
        pkg = self._package
        desc = None
        # the pacman DB has no information on the "base" package,
        # so we need to use the sourceinfo for that
        if pkg.name in state.sourceinfos:
            desc = state.sourceinfos[pkg.name].pkgbasedesc
        if desc is None:
            desc = pkg.desc
        return desc

    @property
    def _package(self) -> Package:
        return self.packages[min(self.packages)]

    @property
    def all_vulnerabilities(self) -> list[Vulnerability]:
        """Returns a list of vulnerabilities for the package, sorted by severity, highest first.
        Also includes ignored vulnerabilities.
        """
        vulnerabilities = get_state().vulnerabilities.get(self.name, [])
        return sorted(vulnerabilities, key=lambda v: v.sort_key, reverse=True)

    @property
    def active_vulnerabilities(self) -> list[Vulnerability]:
        """Like all_vulnerabilities, but excludes ignored vulnerabilities"""
        return [v for v in self.all_vulnerabilities if not v.ignored]

    @property
    def worst_active_vulnerability(self) -> Vulnerability | None:
        """Returns the most severe vulnerability for the package, or None if there is none.
        Ignored vulnerabilities are not considered.
        """
        for v in self.all_vulnerabilities:
            if not v.ignored:
                return v
        return None

    @property
    def can_have_vulnerabilities(self) -> bool:
        """If the package has the metadata required for vulnerabilities to be detected"""
        references = self.pkgextra.references
        # Roughly what our external scanner supports atm
        return "purl" in references or "cpe" in references

    @property
    def has_unaffected_versions(self) -> bool:
        """Returns True if any of the active vulnerabilities has unaffected versions specified"""

        for v in self.active_vulnerabilities:
            if v.unaffected_versions:
                return True
        return False

    @property
    def repos(self) -> list[str]:
        return sorted({p.repo for p in self.packages.values()})

    @property
    def url(self) -> str:
        return self._package.url

    @property
    def arches(self) -> list[str]:
        return sorted({p.arch for p in self.packages.values()})

    @property
    def groups(self) -> list[str]:
        groups: set[str] = set()
        for p in self.packages.values():
            groups.update(p.groups)
        return sorted(groups)

    @property
    def basegroups(self) -> list[str]:
        groups: set[str] = set()
        for p in self.packages.values():
            groups.update(get_base_group_name(p, g) for g in p.groups)
        return sorted(groups)

    @cached_property
    def version(self) -> str:
        # get the newest version
        versions: set[str] = {p.version for p in self.packages.values()}
        return sorted(versions, key=cmp_to_key(vercmp), reverse=True)[0]

    @property
    def git_version(self) -> str:
        # get the newest version
        versions: set[str] = {p.git_version for p in self.packages.values()}
        return sorted(versions, key=cmp_to_key(vercmp), reverse=True)[0]

    @property
    def licenses(self) -> list[list[str]]:
        licenses: list[list[str]] = []
        for p in self.packages.values():
            if p.licenses and p.licenses not in licenses:
                licenses.append(p.licenses)
        return sorted(licenses)

    @property
    def upstream_info(self) -> ExtInfo | None:
        references = self.pkgextra.references
        if "internal" in references:
            return None

        # Take the newest version of the external versions
        newest = None
        fallback = None
        for ext_id, info in sorted(self._external_repo_infos(references)):
            if info.version is None:
                continue
            if ext_id.fallback_only:
                if fallback is None:
                    fallback = info
                else:
                    assert fallback.version is not None
                    if version_is_newer_than(info.version, fallback.version):
                        fallback = info
            else:
                if newest is None:
                    newest = info
                else:
                    assert newest.version is not None
                    if version_is_newer_than(info.version, newest.version):
                        newest = info
        return newest or fallback or None

    @property
    def upstream_version(self) -> str | None:
        """None of no version is available"""
        upstream_info = self.upstream_info
        return upstream_info.version if upstream_info is not None else None

    @property
    def pkgextra(self) -> PkgExtraEntry:
        packages = get_state().pkgextra.packages
        if self.name in packages:
            return packages[self.name]
        return PkgExtraEntry()

    @property
    def urls(self) -> list[tuple[str, str]]:
        return self._package.urls

    def _external_repo_infos(self, references: PackageReferences) -> list[tuple[ExtId, ExtInfo]]:
        ext = []
        guessed_names: tuple[str, ...] | None = None
        state = get_state()
        for ext_id in state.ext_info_ids:
            variants: Iterable[str] = []

            ext_key = ext_id.get_key_from_references(references)
            if ext_key is not None:
                variants = [ext_key]
            elif ext_id.guess_name:
                if guessed_names is None:
                    guessed_names = tuple(get_realname_variants(self))
                variants = guessed_names

            infos = state.get_ext_infos(ext_id)
            for realname in variants:
                if realname in infos:
                    ext.append((ext_id, infos[realname]))
                    break
        return ext

    @property
    def external_infos(self) -> Sequence[tuple[ExtId, ExtInfo]]:
        references = self.pkgextra.references
        # internal package, don't try to link it
        if "internal" in references:
            return []

        ext = self._external_repo_infos(references)
        for purl_str in references.get("purl", []):
            if purl_str is None:
                continue
            purl = PackageURL.from_string(purl_str)
            if purl.type == "cargo":
                ext.append(
                    (
                        ExtId("cargo", "crates.io", True, True),
                        ExtInfo(
                            purl.name, None, 0, f"https://crates.io/crates/{quote(purl.name)}", {}
                        ),
                    )
                )
            elif purl.type == "gem":
                ext.append(
                    (
                        ExtId("gem", "RubyGems", True, True),
                        ExtInfo(
                            purl.name, None, 0, f"https://rubygems.org/gems/{quote(purl.name)}", {}
                        ),
                    )
                )

        # XXX: let repology do the mapping for us
        repology_repo = "msys2_msys2" if self._package.repo == "msys" else "msys2_mingw"
        ext.append(
            (
                ExtId("repology", "Repology", True, True),
                ExtInfo(
                    self.realname,
                    None,
                    0,
                    f"https://repology.org/tools/project-by?repo={quote(repology_repo)}&name_type=srcname&target_page=project_versions&name={quote(self.name)}",
                    {},
                ),
            )
        )

        # XXX: let anitya do the searching for us, unless we have an ID
        project_id = references.get("anitya", [self.realname])[0]
        if project_id is not None:
            ext.append(
                (
                    ExtId("anitya", "Anitya", True, True),
                    ExtInfo(
                        self.realname,
                        None,
                        0,
                        f"https://release-monitoring.org/project/{quote(project_id)}",
                        {},
                    ),
                )
            )

        return sorted(ext)

    @property
    def newer_upstream_version(self) -> str | None:
        version = self.upstream_version
        if version is not None and version_is_newer_than(
            version, extract_upstream_version(self.git_version)
        ):
            return version
        return None

    @cached_property
    def realname(self) -> str:
        if self.name.startswith(self._package.base_prefix):
            return self.name[len(self._package.base_prefix) :]
        return self.name

    @property
    def date(self) -> int:
        """The build date of the newest package"""

        return sorted([p.builddate for p in self.packages.values()])[-1]

    @property
    def repo_url(self) -> str:
        return self._package.repo_url

    @property
    def repo_path(self) -> str:
        return self._package.repo_path

    @property
    def source_url(self) -> str:
        return self._package.source_url

    @property
    def history_url(self) -> str:
        return self._package.history_url

    @property
    def filebug_url(self) -> str:
        return self.repo_url + (
            "/issues/new?template=bug_report.yml&title=" + quote_plus(f"[{self.realname}] ")
        )

    @property
    def searchbug_url(self) -> str:
        return self.repo_url + ("/issues?q=" + quote_plus(f"is:issue is:open {self.realname}"))

    @property
    def source_only_tarball_url(self) -> str:
        return self._package.source_only_tarball_url

    @classmethod
    def from_desc(cls, d: dict[str, list[str]], repo: Repository) -> Source:

        name = d["%NAME%"][0]
        if "%BASE%" not in d:
            if name.startswith(repo.package_prefix):
                base = name[len(repo.package_prefix) :]
            else:
                base = name
        else:
            base = d["%BASE%"][0]

        return cls(base)

    def add_desc(self, d: dict[str, list[str]], repo: Repository) -> None:
        p = Package.from_desc(d, self.name, repo)
        assert p.key not in self.packages
        self.packages[p.key] = p

    def get_info(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "realname": self.realname,
            "url": self.url,
            "version": self.version,
            "descriptions": self.desc,
            "arches": self.arches,
            "repos": self.repos,
            "source_url": self.source_url,
            "build_date": self.date,
            "licenses": self.licenses,
            "groups": self.groups,
        }


class SrcInfoPackage:
    def __init__(
        self,
        pkgbase: str,
        pkgname: str,
        pkgver: str,
        pkgrel: str,
        repo: str,
        repo_url: str,
        repo_path: str,
        date: str,
        pkgbasedesc: str | None,
    ):
        self.pkgbase = pkgbase
        self.pkgname = pkgname
        self.pkgver = pkgver
        self.pkgrel = pkgrel
        self.repo = repo
        self.repo_url = repo_url
        self.repo_path = repo_path
        # iso 8601 to UTC without a timezone
        self.date = datetime.fromisoformat(date).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
        self.epoch: str | None = None
        self.depends: dict[str, set[str]] = {}
        self.makedepends: dict[str, set[str]] = {}
        self.provides: dict[str, set[str]] = {}
        self.conflicts: dict[str, set[str]] = {}
        self.replaces: set[str] = set()
        self.sources: list[str] = []
        self.pkgbasedesc = pkgbasedesc

    @property
    def history_url(self) -> str:
        return self.repo_url + ("/commits/master/" + quote(self.repo_path))

    @property
    def source_url(self) -> str:
        return self.repo_url + ("/tree/master/" + quote(self.repo_path))

    @property
    def build_version(self) -> str:
        version = f"{self.pkgver}-{self.pkgrel}"
        if self.epoch:
            version = f"{self.epoch}~{version}"
        return version

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.pkgname} {self.build_version}>"

    @classmethod
    def for_srcinfo(
        cls, srcinfo: str, repo: str, repo_url: str, repo_path: str, date: str
    ) -> set[SrcInfoPackage]:
        # parse pkgbase and then each pkgname
        base: dict[str, list[str]] = {}
        sub: dict[str, dict[str, list[str]]] = {}
        current = None
        for line in srcinfo.splitlines():
            line = line.strip()
            if not line:
                continue

            key, value = line.split(" =", 1)
            value = value.strip()
            values = [value] if value else []

            if current is None and key == "pkgbase":
                current = base
            elif key == "pkgname":
                name = line.split(" = ", 1)[-1]
                sub[name] = {}
                current = sub[name]
            if current is None:
                continue

            current.setdefault(key, []).extend(values)

        # everything not set in the packages, take from the base
        for bkey, bvalue in base.items():
            for items in sub.values():
                if bkey not in items:
                    items[bkey] = bvalue

        # special case: the base description is overwritten by the sub packages
        # but we still want to use it for the "base" package
        pkgbasedesc = base["pkgdesc"][0] if base.get("pkgdesc") else None

        packages = set()
        for name, pkg in sub.items():
            pkgbase = pkg["pkgbase"][0]
            pkgname = pkg["pkgname"][0]
            pkgver = pkg.get("pkgver", [""])[0]
            pkgrel = pkg.get("pkgrel", [""])[0]
            epoch = pkg.get("epoch", [""])[0]
            package = cls(
                pkgbase, pkgname, pkgver, pkgrel, repo, repo_url, repo_path, date, pkgbasedesc
            )
            package.epoch = epoch
            package.depends = split_depends(pkg.get("depends", []))
            package.makedepends = split_depends(pkg.get("makedepends", []))
            package.conflicts = split_depends(pkg.get("conflicts", []))
            package.provides = split_depends(pkg.get("provides", []))
            package.replaces = set(pkg.get("replaces", []))
            package.sources = pkg.get("sources", [])
            package.pkgbasedesc = pkgbasedesc
            packages.add(package)
        return packages


@dataclass
class _StateScope:
    state: AppState | None


_published_state = AppState()
_current_state: ContextVar[_StateScope] = ContextVar("current_app_state", default=_StateScope(None))


def get_state() -> AppState:
    state = _current_state.get().state
    return state if state is not None else _published_state


@contextmanager
def use_state(state: AppState) -> Generator[None]:
    scope = _StateScope(state)
    token = _current_state.set(scope)
    try:
        yield
    finally:
        # Free-threaded Python can copy this context into long-lived worker
        # threads. Release the snapshot there too when its scope ends.
        scope.state = None
        _current_state.reset(token)


def publish_state(state: AppState) -> None:
    global _published_state
    _published_state = state


def find_packages(query: str, qtype: str) -> list[Package | Source]:
    state = get_state()
    if qtype not in ["pkg", "binpkg"]:
        qtype = "pkg"
    parts = query.split()
    parts_lower = [p.lower() for p in parts]
    res_pkg: list[tuple[float, Package | Source]] = []

    def get_score(name: str, parts: list[str]) -> float:
        score = 0.0
        for part in parts:
            if part not in name:
                return -1
            score += name.count(part) * len(part) / len(name)
        return score

    if not query:
        pass
    elif qtype == "pkg":
        for s in state.sources.values():
            score = get_score(s.realname.lower(), parts_lower)
            if score >= 0:
                res_pkg.append((score, s))
                continue
            score = get_score(s.name.lower(), parts_lower)
            if score >= 0:
                res_pkg.append((score, s))
        res_pkg.sort(key=lambda e: (-e[0], e[1].name.lower()))
    elif qtype == "binpkg":
        for s in state.sources.values():
            for sub in s.packages.values():
                score = get_score(sub.realname.lower(), parts_lower)
                if score >= 0:
                    res_pkg.append((score, sub))
                    continue
                score = get_score(sub.name.lower(), parts_lower)
                if score >= 0:
                    res_pkg.append((score, sub))
        res_pkg.sort(key=lambda e: (-e[0], e[1].name.lower()))

    return [r[1] for r in res_pkg]
