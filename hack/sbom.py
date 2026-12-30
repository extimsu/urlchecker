#!/usr/bin/env python3
"""Writes an SPDX SBOM for the binary to stdout: python3 hack/sbom.py VERSION

Scanners cannot see inside a Blood binary, so this reads the pinned dependencies from package.blood
and package.lock instead.
"""
import datetime
import json
import os
import re
import sys

root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
manifest = open(f"{root}/package.blood").read()
lock = open(f"{root}/package.lock").read()
version = sys.argv[1]
toolchain = re.search(r'toolchain: "(.+?)"', manifest)[1]

packages = [("urlchecker", version, "https://github.com/extimsu/urlchecker", f"pkg:github/extimsu/urlchecker@v{version}", "MIT"),
            ("blood", toolchain, "https://github.com/anomalyco/blood", f"pkg:github/anomalyco/blood@v{toolchain}", "NOASSERTION")]
for dep in re.findall(r"LockedDep \{(.*?)\n    \}", lock, re.S):
    name, url, commit, path = (re.search(rf'\b{k}: "(.+?)"', dep)[1] for k in ("name", "url", "commit", "path"))
    packages.append((f"blood-{name}", commit, url, f"pkg:github/anomalyco/blood@{commit}#{path}", "NOASSERTION"))
awslc = re.search(r"/awslc-([0-9.]+)", manifest)[1]
packages.append(("aws-lc", awslc, "https://github.com/aws/aws-lc", f"pkg:github/aws/aws-lc@v{awslc}", "NOASSERTION"))
assert len(packages) == 3 + lock.count("LockedDep {"), "package.lock has a dependency this script cannot read"

now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
ids = ["SPDXRef-" + re.sub(r"[^A-Za-z0-9.-]", "-", p[0]) for p in packages]
json.dump({
    "spdxVersion": "SPDX-2.3", "dataLicense": "CC0-1.0", "SPDXID": "SPDXRef-DOCUMENT", "name": f"urlchecker-{version}",
    "documentNamespace": f"https://github.com/extimsu/urlchecker/sbom/{version}",
    "creationInfo": {"created": now, "creators": ["Tool: urlchecker-hack-sbom"]},
    "packages": [{"SPDXID": i, "name": n, "versionInfo": v, "downloadLocation": u, "filesAnalyzed": False,
                  "licenseConcluded": "NOASSERTION", "licenseDeclared": lic, "copyrightText": "NOASSERTION",
                  "externalRefs": [{"referenceCategory": "PACKAGE-MANAGER", "referenceType": "purl", "referenceLocator": purl}]}
                 for i, (n, v, u, purl, lic) in zip(ids, packages)],
    "relationships": [{"spdxElementId": "SPDXRef-DOCUMENT", "relationshipType": "DESCRIBES", "relatedSpdxElement": ids[0]}]
                     + [{"spdxElementId": ids[0], "relationshipType": "DEPENDS_ON", "relatedSpdxElement": i} for i in ids[1:]],
}, sys.stdout, indent=2)
