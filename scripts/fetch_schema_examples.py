#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 California Institute of Technology.
# SPDX-License-Identifier: BSD-3-Clause

"""Download DataCite schema test files for a schema version.

Fetches ``metadata.xsd``, ``include/*.xsd`` and ``example/*.xml`` for
``source/meta/kernel-<version>`` from https://github.com/datacite/schema,
pinned to a single commit, and writes them into ``tests/data``:

* ``tests/data/<version>/metadata.xsd``
* ``tests/data/<version>/include/*.xsd``
* ``tests/data/<version>/datacite-example-*-v4.xml``
* ``tests/data/datacite-v<version>-full-example.xml`` (from
  ``datacite-example-full-v4.xml``)

For each example XML, the DOI in its ``<identifier>`` is looked up in the
DataCite test REST API (``https://api.test.datacite.org/dois/<doi>``) and the
metadata attributes are saved as a ``.json`` file next to the XML. The JSON is
normalised to the format used by the existing test data: only metadata keys
are kept, ``null`` values are dropped, ``publicationYear`` is a string and
``types`` only keeps ``resourceType``/``resourceTypeGeneral``.

The API serves the *current* record for a DOI, and upstream reuses DOIs
across schema versions, so a warning is printed when a record's
``schemaVersion`` names a different version. (Most records only report
``kernel-4``, so check the JSON against the XML when it matters.)

The upstream commit and the API records' ``updated`` timestamps are recorded
in ``tests/data/<version>/SOURCE.rst``.

Usage::

    python scripts/fetch_schema_examples.py 4.6 4.7
    python scripts/fetch_schema_examples.py 4.6 --ref <sha-or-branch>
    python scripts/fetch_schema_examples.py 4.5 --force   # overwrite
    python scripts/fetch_schema_examples.py 4.6 --no-json # XML/XSD only

Set ``GITHUB_TOKEN`` to avoid the unauthenticated API rate limit.
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = "datacite/schema"
API = f"https://api.github.com/repos/{REPO}"
RAW = f"https://raw.githubusercontent.com/{REPO}"
DATA_DIR = Path(__file__).resolve().parent.parent / "tests" / "data"
FULL_EXAMPLE = "datacite-example-full-v4.xml"
DATACITE_API = "https://api.test.datacite.org/dois"
DATACITE_PARAMS = "publisher=true&affiliation=true"

# Metadata attributes kept in the JSON test files, in output order.
METADATA_KEYS = [
    "doi",
    "prefix",
    "suffix",
    "alternateIdentifiers",
    "creators",
    "titles",
    "publisher",
    "container",
    "publicationYear",
    "subjects",
    "contributors",
    "dates",
    "language",
    "types",
    "relatedIdentifiers",
    "relatedItems",
    "sizes",
    "formats",
    "version",
    "rightsList",
    "descriptions",
    "geoLocations",
    "fundingReferences",
    "url",
    "schemaVersion",
]
# API attributes that are not part of the metadata and are dropped silently.
# Anything outside METADATA_KEYS and this list triggers a warning, since it may
# be a new schema property.
IGNORED_KEYS = {
    "identifiers",
    "xml",
    "contentUrl",
    "metadataVersion",
    "source",
    "isActive",
    "state",
    "reason",
    "viewCount",
    "viewsOverTime",
    "downloadCount",
    "downloadsOverTime",
    "referenceCount",
    "citationCount",
    "citationsOverTime",
    "partCount",
    "partOfCount",
    "versionCount",
    "versionOfCount",
    "created",
    "registered",
    "published",
    "updated",
}


def _get(url, accept="application/vnd.github+json"):
    headers = {"Accept": accept, "User-Agent": "datacite-fetch-schema-examples"}
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith(API):
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers)) as r:
        return r.read()


def _get_json(url):
    return json.loads(_get(url))


def resolve_commit(ref):
    """Return (sha, date, message) for a branch, tag or sha."""
    data = _get_json(f"{API}/commits/{ref}")
    return data["sha"], data["commit"]["committer"]["date"], data["commit"]["message"]


def last_commit_for_path(sha, path):
    """Return (sha, date, message) of the last commit touching ``path``."""
    data = _get_json(f"{API}/commits?sha={sha}&path={path}&per_page=1")
    if not data:
        return None
    c = data[0]
    return c["sha"], c["commit"]["committer"]["date"], c["commit"]["message"]


def list_files(sha, prefix):
    """List blob paths under ``prefix`` at commit ``sha``."""
    tree = _get_json(f"{API}/git/trees/{sha}?recursive=1")
    if tree.get("truncated"):
        sys.exit("error: GitHub tree listing was truncated")
    return [
        e["path"]
        for e in tree["tree"]
        if e["type"] == "blob" and e["path"].startswith(prefix + "/")
    ]


def extract_doi(xml_path):
    """Return the DOI from an example's ``<identifier identifierType="DOI">``."""
    m = re.search(
        r'<identifier\s+identifierType="DOI"\s*>\s*([^<\s]+)\s*<',
        xml_path.read_text(encoding="utf-8"),
    )
    return m.group(1) if m else None


def fetch_datacite_json(doi):
    """Return (normalised metadata, raw attributes, api url) for a DOI."""
    url = f"{DATACITE_API}/{urllib.parse.quote(doi)}?{DATACITE_PARAMS}"
    data = json.loads(_get(url, accept="application/vnd.api+json"))
    attrs = data["data"]["attributes"]
    unknown = sorted(set(attrs) - set(METADATA_KEYS) - IGNORED_KEYS)
    if unknown:
        print(f"    warning: {doi}: unhandled API attributes {unknown}")
    meta = {k: attrs[k] for k in METADATA_KEYS if attrs.get(k) is not None}
    if "publicationYear" in meta:
        meta["publicationYear"] = str(meta["publicationYear"])
    if "types" in meta:
        meta["types"] = {
            k: meta["types"][k]
            for k in ("resourceType", "resourceTypeGeneral")
            if k in meta["types"]
        }
    return meta, attrs, url


def destination(version, rel):
    """Map a path relative to kernel-<version>/ to a local destination."""
    vdir = DATA_DIR / version
    if rel == "metadata.xsd":
        return vdir / "metadata.xsd"
    if rel.startswith("include/") and rel.endswith(".xsd"):
        return vdir / rel
    if rel.startswith("example/") and rel.endswith(".xml"):
        name = rel.split("/", 1)[1]
        if name == FULL_EXAMPLE:
            return DATA_DIR / f"datacite-v{version}-full-example.xml"
        return vdir / name
    return None


def fetch_version(
    version, sha, commit_date, dry_run=False, force=False, with_json=True
):
    prefix = f"source/meta/kernel-{version}"
    paths = list_files(sha, prefix)
    if not paths:
        sys.exit(f"error: {prefix} not found at {sha}")

    if not force and not dry_run:
        dests = [destination(version, p[len(prefix) + 1 :]) for p in paths]
        dests = [d for d in dests if d is not None]
        if with_json:
            dests += [d.with_suffix(".json") for d in dests if d.suffix == ".xml"]
        existing = [d for d in dests if d.exists()]
        if existing:
            for d in existing:
                print(f"  exists: {d.relative_to(DATA_DIR.parent.parent)}")
            sys.exit(f"error: files for {version} already exist; use --force")

    written = []
    for path in sorted(paths):
        rel = path[len(prefix) + 1 :]
        dest = destination(version, rel)
        if dest is None:
            continue
        print(f"  {path} -> {dest.relative_to(DATA_DIR.parent.parent)}")
        if not dry_run:
            content = _get(f"{RAW}/{sha}/{path}", accept="*/*")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        written.append((path, dest))

    json_records = []
    if with_json:
        for _, xml_dest in written:
            if xml_dest.suffix != ".xml":
                continue
            json_dest = xml_dest.with_suffix(".json")
            rel_json = json_dest.relative_to(DATA_DIR.parent.parent)
            if dry_run:
                print(f"  {DATACITE_API}/<doi> -> {rel_json}")
                continue
            doi = extract_doi(xml_dest)
            if not doi:
                print(f"    warning: no DOI in {xml_dest.name}; skipping JSON")
                continue
            try:
                meta, attrs, url = fetch_datacite_json(doi)
            except urllib.error.HTTPError as e:
                print(f"    warning: {doi}: HTTP {e.code}; skipping JSON")
                continue
            print(f"  {url} -> {rel_json}")
            m = re.search(r"kernel-(\d+\.\d+)$", attrs.get("schemaVersion") or "")
            if m and m.group(1) != version:
                print(
                    f"    warning: {doi} is registered as "
                    f"{attrs.get('schemaVersion')}, not kernel-{version}"
                )
            json_dest.write_text(
                json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            json_records.append((url, attrs, json_dest))

    last = last_commit_for_path(sha, prefix)
    source = DATA_DIR / version / "SOURCE.rst"
    lines = [
        f"DataCite Metadata Schema {version} test files",
        "=" * len(f"DataCite Metadata Schema {version} test files"),
        "",
        f"Downloaded from https://github.com/{REPO}/tree/{sha}/{prefix}",
        "by ``scripts/fetch_schema_examples.py``.",
        "",
        f"- Repository: https://github.com/{REPO}",
        f"- Commit: ``{sha}`` ({commit_date})",
    ]
    if last:
        summary = last[2].splitlines()[0]
        lines.append(
            f"- Last commit touching ``{prefix}``: ``{last[0]}`` ({last[1]}) - {summary}"
        )
    lines += [
        f"- Retrieved: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
        "Files",
        "-----",
        "",
    ]
    for path, dest in written:
        lines.append(f"- ``{path}`` -> ``{dest.relative_to(DATA_DIR)}``")
    if json_records:
        lines += [
            "",
            "JSON",
            "----",
            "",
            f"Converted from the DataCite test REST API ({DATACITE_API}),",
            "using the DOI in each example XML.",
            "",
        ]
        for url, attrs, dest in json_records:
            lines.append(
                f"- {url} (schemaVersion ``{attrs.get('schemaVersion')}``, "
                f"updated {attrs.get('updated')}) -> ``{dest.relative_to(DATA_DIR)}``"
            )
    lines.append("")
    print(f"  record -> {source.relative_to(DATA_DIR.parent.parent)}")
    if not dry_run:
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("\n".join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("versions", nargs="+", help="schema versions, e.g. 4.6 4.7")
    parser.add_argument(
        "--ref", default="master", help="branch, tag or commit (default: master)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show what would be written"
    )
    parser.add_argument(
        "--force", action="store_true", help="overwrite existing files"
    )
    parser.add_argument(
        "--no-json",
        action="store_true",
        help="skip downloading JSON from the DataCite test API",
    )
    args = parser.parse_args()

    sha, date, _ = resolve_commit(args.ref)
    print(f"{REPO}@{args.ref} -> {sha} ({date})")
    for version in args.versions:
        print(f"kernel-{version}:")
        fetch_version(
            version,
            sha,
            date,
            dry_run=args.dry_run,
            force=args.force,
            with_json=not args.no_json,
        )


if __name__ == "__main__":
    main()
