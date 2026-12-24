from pathlib import Path

import licensedcode

from provgrep import chunks
from provgrep.licenses import (
    CODE_SUFFIXES,
    UNKNOWN,
    Evidence,
    _combine,
    _resolve,
    _Scope,
    header_end,
    permissive,
    resolve_tree,
    shareable,
)


def test_header_ends_at_the_first_statement() -> None:
    py = '#!/usr/bin/env python\n# Copyright 2020 A\n"""Module.\n\nLicensed MIT.\n"""\nimport os\n'
    assert header_end(py, ".py") == 6
    c = "/* Copyright 2020 A\n * SPDX-License-Identifier: MIT\n */\n#include <stdio.h>\n"
    assert header_end(c, ".c") == 3  # `#include` is code in C, not a comment
    js = "#!/usr/bin/env node\n// SPDX-License-Identifier: MIT\nconst a = 1;\n"
    assert header_end(js, ".js") == 2
    assert header_end('x = 1\n"""not a header"""\n', ".py") == 0
    hs = "{- Copyright 2020 A\n   SPDX-License-Identifier: MIT -}\n-- | Module.\nmodule M where\n"
    assert header_end(hs, ".hs") == 3
    rkt = "#lang racket/base\n;; Copyright 2020 A\n;; MIT\n(provide f)\n"
    assert header_end(rkt, ".rkt") == 3  # `#lang` first, the notice after it
    nim = "##[ Copyright 2020 A\nMIT ]##\n# More.\nimport os\n"
    assert header_end(nim, ".nim") == 3
    # Nested block comments end with the outer one; C's do not nest.
    ml = "(* Copyright 2020 A\n   (* see below *)\n   Licensed under MIT *)\nlet x = 1\n"
    assert header_end(ml, ".ml") == 3
    hs = "{- Copyright {- 2020 -} A\n   MIT -}\nmodule M where\n"
    assert header_end(hs, ".hs") == 2
    nested = "##[ Copyright 2020 A\n#[ inner ]#\nMIT ]##\nimport os\n"
    assert header_end(nested, ".nim") == 3
    c = "/* Copyright 2020 A /* MIT\n */\nint x;\n"
    assert header_end(c, ".c") == 2


def test_every_language_cut_is_resolved() -> None:
    # A file cut into units but not resolved is never staged: its language would not be indexed.
    assert chunks.SUFFIXES <= CODE_SUFFIXES


def test_levels() -> None:
    mit_file = _Scope(0, "MIT", (Evidence("license_file", "LICENSE", "MIT"),))
    gpl_header = Evidence("header", "a.py", "GPL-3.0-or-later")
    own = _resolve(gpl_header, mit_file, None)
    assert (own.expression, own.level, own.conflict) == ("GPL-3.0-or-later", "A", True)

    both = _Scope(0, "MIT AND Apache-2.0", (Evidence("license_file", "LICENSE-MIT", "MIT"),))
    dual = _Scope(
        0, "MIT OR Apache-2.0", (Evidence("manifest", "Cargo.toml", "MIT OR Apache-2.0"),)
    )
    agreed = _resolve(None, both, dual)
    assert (agreed.expression, agreed.level) == ("MIT OR Apache-2.0", "B")

    vendored = _Scope(2, "BSD-3-Clause", (Evidence("license_file", "x/y/LICENSE", "BSD-3-Clause"),))
    root_manifest = _Scope(0, "MIT", (Evidence("manifest", "pyproject.toml", "MIT"),))
    deeper = _resolve(None, vendored, root_manifest)
    assert (deeper.expression, deeper.level, deeper.conflict) == ("BSD-3-Clause", "C", True)

    copying = _Scope(0, "LGPL-2.1-only", (Evidence("license_file", "COPYING", "LGPL-2.1-only"),))
    later = _Scope(0, "LGPL-2.1-or-later", (Evidence("manifest", "setup.py", "LGPL-2.1-or-later"),))
    gnu = _resolve(None, copying, later)
    assert (gnu.expression, gnu.level) == ("LGPL-2.1-or-later", "B")  # texts never say "or later"

    assert _resolve(None, None, None).level == "X"


def test_combine_flattens_and_drops_pointers_and_clas() -> None:
    pointer = "LicenseRef-scancode-unknown-license-reference"
    assert _combine(["MIT AND (MIT AND Apache-2.0)", f"{pointer} AND MIT"]) == "MIT AND Apache-2.0"
    assert _combine([pointer]) is None
    assert _combine(["MIT AND LicenseRef-scancode-generic-cla"]) == "MIT"


def test_permissive() -> None:
    assert permissive("MIT OR GPL-2.0-only")
    assert not permissive("MIT AND GPL-2.0-only")
    assert permissive("LicenseRef-scancode-public-domain")
    assert not permissive("MPL-2.0")
    assert not permissive(None)


def test_resolve_tree(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nlicense = "MIT"\n')
    (tmp_path / "LICENSE").write_text(
        "Permission is hereby granted, free of charge, to any person obtaining a copy\n"
        'of this software and associated documentation files (the "Software"), to deal\n'
        "in the Software without restriction, including without limitation the rights\n"
        "to use, copy, modify, merge, publish, distribute, sublicense, and/or sell\n"
        "copies of the Software, and to permit persons to whom the Software is\n"
        "furnished to do so, subject to the following conditions:\n\n"
        "The above copyright notice and this permission notice shall be included in\n"
        "all copies or substantial portions of the Software.\n"
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "plain.py").write_text("def f():\n    return 'MIT or GPL'\n")
    (tmp_path / "pkg" / "gpl.py").write_text("# SPDX-License-Identifier: GPL-2.0-or-later\nx = 1\n")
    # A byte-order mark before the header, as some editors write it: the header still counts.
    gpl_c = "// Copyright 2014 A\n// SPDX-License-Identifier: GPL-2.0-or-later\nint x;\n"
    (tmp_path / "pkg" / "bom.c").write_text(gpl_c, encoding="utf-8-sig")
    resolved = resolve_tree(tmp_path)
    assert (resolved["pkg/bom.c"].expression, resolved["pkg/bom.c"].level) == (
        "GPL-2.0-or-later",
        "A",
    )
    assert resolved["pkg/bom.c"].notices == ("Copyright 2014 A",)
    assert resolved["pkg/plain.py"].level == "B"  # the string in the code is not its license
    assert resolved["pkg/plain.py"].expression == "MIT"
    assert resolved["pkg/gpl.py"].expression == "GPL-2.0-or-later"
    assert resolved["pkg/gpl.py"].level == "A"


def test_notices(tmp_path: Path) -> None:
    # ScanCode's own copy of the GPL text: it states the FSF's copyright on the license itself.
    data = Path(licensedcode.__file__).parent / "data" / "licenses" / "gpl-3.0.LICENSE"
    gpl = data.read_text(encoding="utf-8").split("---", 2)[2]
    (tmp_path / "COPYING").write_text(gpl)
    (tmp_path / "a.c").write_text("int a(void) { return 0; }\n")
    (tmp_path / "b.c").write_text(
        "/* Copyright (C) 2021 Jane Doe <jane@example.org>\n"
        " * SPDX-License-Identifier: GPL-3.0-or-later */\nint b(void) { return 0; }\n"
    )
    resolved = resolve_tree(tmp_path)
    assert resolved["a.c"].expression == "GPL-3.0-only"
    assert resolved["a.c"].notices == ()  # not the FSF's, which is on the license text
    assert resolved["b.c"].notices == ("Copyright (c) 2021 Jane Doe",)  # no email address

    # A copy of the GPL-2.0 with the FSF's old address matches a variant rule, not gpl-2.0.LICENSE.
    rules = Path(licensedcode.__file__).parent / "data" / "rules"
    variant = (rules / "gpl-2.0_temple_variant.RULE").read_text(encoding="utf-8").split("---", 2)[2]
    (tmp_path / "COPYING").write_text(variant)
    assert resolve_tree(tmp_path)["a.c"].notices == ()


def _text(key: str) -> str:
    """ScanCode's own copy of a license's text."""
    data = Path(licensedcode.__file__).parent / "data" / "licenses" / f"{key}.LICENSE"
    return data.read_text(encoding="utf-8").split("---", 2)[2].strip()


# What published license files add to the license they start from, quoted from the files.
# langgenius/dify at LICENSE
DIFY = """# Open Source License

Dify is licensed under a modified version of the Apache License 2.0, with the following additional conditions:

1. Dify may be utilized commercially, including as a backend service for other applications or as an application development platform for enterprises. Should the conditions below be met, a commercial license must be obtained from the producer:

a. Multi-tenant service: Unless explicitly authorized by Dify in writing, you may not use the Dify source code to operate a multi-tenant environment.
"""  # noqa: E501
# open-webui/open-webui at LICENSE, between the third clause of the BSD license and its disclaimer
OPEN_WEBUI = """4. Notwithstanding any other provision of this License, and as a material
   condition of the rights granted herein, licensees are strictly prohibited
   from altering, removing, obscuring, or replacing any "Open WebUI"
   branding, including but not limited to the name, logo, or any visual,
   textual, or symbolic identifiers that distinguish the software and its
   interfaces, in any deployment or distribution, except in the following
"""
# bluekitchen/btstack at LICENSE, in the same place
BTSTACK = """4. Any redistribution, use, or modification is done solely for
   personal benefit and not for any commercial purpose or for
   monetary gain.
"""
# pathwaycom/pathway at LICENSE.txt, before the Apache License it changes to
PATHWAY = """License:
    BSL 1.1

Licensor:
    Pathway Technology Inc. and its affiliates, including NavAlgo SAS

Additional Use Grant:
    - you may not move, change, disable, or circumvent any license key
    or resource limiting functionality that may be present in the software,
"""
# different-ai/openwork at LICENSE, before the MIT license
OPENWORK = """Copyright (c) 2026-present Different AI, Inc.

Portions of this software are licensed as follows:

* All content that resides under the /ee directory of this repository is
  licensed under the OpenWork Enterprise Edition (EE) License defined in
  "ee/LICENSE". Versions of that content made available before the EE
  License was adopted remain governed by the license they were distributed
  under (the Functional Source License, Version 1.1, MIT Future License).
* All third party components incorporated into the OpenWork Software are
  licensed under the original license provided by the owner of the
  applicable component.
* Content outside of the above mentioned directories or restrictions above
  is available under the "MIT" license as defined below.
"""
# different-ai/openwork at ee/LICENSE
OPENWORK_EE = """The OpenWork Enterprise Edition (EE) License (the "EE License")

With regard to the OpenWork Software in this directory:

This software and associated documentation files (the "Software") may only
be used in production if you
"""


# novuhq/novu at LICENSE-ENTERPRISE. Its README says that all of enterprise/ is under it.
NOVU = """Portions of this software are licensed as follows:

* All content that resides under https://github.com/novuhq/novu/tree/next/enterprise/packages and is licensed under the license defined in "https://github.com/novuhq/novu/blob/next/EE-PACKAGES-LICENSE".
* Content outside of the above mentioned directories or restrictions above is available under the "MIT" license as defined below.

Novu Proprietary Software License

You may not rent, lease, lend, sell, redistribute, sublicense or provide commercial hosting services with the Software. You may not use the Software without obtaining prior written approval from Novu.
"""  # noqa: E501
# strapi/strapi at packages/core/admin/LICENSE: the terms of ee/ are in the file, before the rest
STRAPI = """Portions of the Strapi software are licensed as follows:

* All software that resides under an "ee/" directory (the "EE Software"), if that directory exists, is licensed under the license defined below.

Enterprise License

If you or the company you represent has entered into a written agreement referencing the Enterprise Edition of the Strapi source code available at https://github.com/strapi/strapi, then such agreement applies to your use of the Enterprise Edition of the Strapi Software.

* All software outside of the above-mentioned directories or restrictions above is available under the "MIT Expat" license as set forth below.

MIT Expat License
"""  # noqa: E501


def _license_of(tmp_path: Path, license_text: str) -> str | None:
    (tmp_path / "LICENSE").write_text(license_text, encoding="utf-8")
    (tmp_path / "a.py").write_text("x = 1\n")
    return resolve_tree(tmp_path)["a.py"].expression


def test_terms_added_to_a_permissive_license_are_not_permissive(tmp_path: Path) -> None:
    apache, bsd = _text("apache-2.0"), _text("bsd-new")
    clauses, disclaimer = bsd[: bsd.index("THIS SOFTWARE")], bsd[bsd.index("THIS SOFTWARE") :]
    for changed in (
        f"{DIFY}\n{apache}",
        f"{clauses}\n{OPEN_WEBUI}\n{disclaimer}",
        f"{clauses}\n{BTSTACK}\n{disclaimer}\nPlease inquire about commercial licensing options",
        f"{PATHWAY}\n{apache}",
        OPENWORK_EE,
    ):
        expression = _license_of(tmp_path, changed)
        assert expression is not None
        assert UNKNOWN in expression
        assert not permissive(expression)
    # Words that ask for nothing: a title, a list of bundled code, a pointer to other notices.
    bundled = (
        "Example Database\n\nThis product bundles the following components, each under the license "
        "in its own directory: hashing by Jane Doe, parsing by John Doe, compression by the zlib "
        "authors, and icons by the Example Project. See NOTICE for the names of everyone who "
        "contributed.\n\n"
    )
    assert _license_of(tmp_path, bundled + apache) == "Apache-2.0"


def test_directories_a_license_file_sets_apart(tmp_path: Path) -> None:
    (tmp_path / "LICENSE").write_text(f"{OPENWORK}\n{_text('mit')}", encoding="utf-8")
    for directory in ("app", "ee/api", "app/ee"):
        (tmp_path / directory).mkdir(parents=True)
        (tmp_path / directory / "a.ts").write_text("export const a = 1;\n")
    (tmp_path / "ee" / "api" / "package.json").write_text('{"name": "api", "license": "MIT"}')
    resolved = resolve_tree(tmp_path)
    assert resolved["app/a.ts"].expression == "MIT"
    assert resolved["app/ee/a.ts"].expression == UNKNOWN
    assert not permissive(resolved["ee/api/a.ts"].expression)  # whatever its manifest says
    (tmp_path / "ee" / "LICENSE").write_text(OPENWORK_EE, encoding="utf-8")
    assert not permissive(resolve_tree(tmp_path)["ee/api/a.ts"].expression)
    # The file that sets them apart may name no license itself, and leave it to the one beside it.
    # superplanehq/superplane at LICENSE, without the Apache License that follows
    (tmp_path / "ee" / "LICENSE").unlink()
    (tmp_path / "LICENSE").write_text(
        "Files in the '/ee' directory are subject to the SuperPlane Enterprise Edition License "
        "located in the 'ee/LICENSE' file.\n"
    )
    (tmp_path / "LICENSE-MIT").write_text(_text("mit"), encoding="utf-8")
    resolved = resolve_tree(tmp_path)
    assert resolved["app/a.ts"].expression == "MIT"
    assert not permissive(resolved["ee/api/a.ts"].expression)


def test_a_short_prohibition_is_heard(tmp_path: Path) -> None:
    mit = _text("mit")
    for clause in (
        "Commercial use is prohibited.",
        "You may not sell this software.",
        "For non-commercial use only.",
        "禁止商用。",
    ):
        # Above the license, below it, on its last line, and inside it.
        inside = mit.replace("following conditions:", f"following conditions: {clause}", 1)
        assert inside != mit
        for changed in (f"{clause}\n\n{mit}", f"{mit}\n{clause}", f"{mit} {clause}", inside):
            expression = _license_of(tmp_path, changed)
            assert not permissive(expression), changed
            assert not shareable(expression)
    # In a license file of its own, nearer than the project's.
    assert _license_of(tmp_path, mit) == "MIT"
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.py").write_text("x = 1\n")
    (tmp_path / "sub" / "LICENSE").write_text("Commercial use is prohibited.")
    assert resolve_tree(tmp_path)["sub/a.py"].expression == UNKNOWN
    # What the text of a license says itself forbids nothing more, nor does the use of a name.
    assert _license_of(tmp_path, _text("apache-2.0")) == "Apache-2.0"
    assert _license_of(tmp_path, f"{mit}\nYou may not use the name of Acme to sell it.") == "MIT"


def test_what_is_beside_a_reservation(tmp_path: Path) -> None:
    mit = _text("mit")
    enterprise = "enterprise/workers/observer/src/session-observer.ts"  # its real path in Novu
    community = "apps/api/src/app.ts"
    for path in (enterprise, community, "ee/a.ts", "ee/sub/a.ts", "ee/vendor/x/a.ts", "ee/own.ts"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("export const a = 1;\n")
    (tmp_path / "LICENSE-MIT").write_text(mit, encoding="utf-8")
    (tmp_path / "LICENSE-ENTERPRISE").write_text(NOVU, encoding="utf-8")
    resolved = resolve_tree(tmp_path)
    assert resolved[community].expression == "MIT"
    assert resolved[enterprise].expression == UNKNOWN
    assert resolved[enterprise].conflict
    reserved = Evidence("reserved_directory", "enterprise", UNKNOWN)
    assert reserved in resolved[enterprise].evidence
    (tmp_path / "LICENSE-ENTERPRISE").unlink()

    # Terms beside a reservation that nothing ties to its directories are the whole project's.
    (tmp_path / "LICENSE").write_text(f"{OPENWORK}\n{mit}", encoding="utf-8")
    assert resolve_tree(tmp_path)[community].expression == "MIT"
    (tmp_path / "LICENSE-commercial").write_text("Commercial use is prohibited.")
    assert not permissive(resolve_tree(tmp_path)[community].expression)
    (tmp_path / "LICENSE-commercial").unlink()
    # So is what the reservation forbids in a sentence that names no directory.
    everything = OPENWORK.replace(
        '"ee/LICENSE".', '"ee/LICENSE". Commercial use of this agreement is prohibited.', 1
    )
    (tmp_path / "LICENSE").write_text(f"{everything}\n{mit}", encoding="utf-8")
    assert not permissive(resolve_tree(tmp_path)[community].expression)

    # A permissive license in a reserved directory is not taken for its code, but for a vendored
    # project's.
    (tmp_path / "LICENSE").write_text(f"{OPENWORK}\n{mit}", encoding="utf-8")
    (tmp_path / "ee/own.ts").write_text("// SPDX-License-Identifier: MIT\nexport const a = 1;\n")
    for directory in ("ee/sub", "ee/vendor/x"):
        (tmp_path / directory / "LICENSE").write_text(mit, encoding="utf-8")
    resolved = resolve_tree(tmp_path)
    for path in ("ee/sub/a.ts", "ee/own.ts"):
        assert resolved[path].expression == f"MIT AND {UNKNOWN}"
        assert resolved[path].conflict
    assert resolved["ee/vendor/x/a.ts"].expression == "MIT"

    # Terms given in the file itself end where it goes back to the rest.
    (tmp_path / "LICENSE").write_text(f"{STRAPI}\n{mit}", encoding="utf-8")
    resolved = resolve_tree(tmp_path)
    assert (resolved[community].expression, resolved["ee/a.ts"].expression) == ("MIT", UNKNOWN)


def test_shareable() -> None:
    for expression, shown in (
        ("MIT AND GPL-3.0-only", True),
        (f"MIT AND {UNKNOWN}", False),
        ("Apache-2.0 AND BUSL-1.1", False),
        ("MIT AND LicenseRef-scancode-commons-clause", False),
        ("(MIT AND BUSL-1.1) OR Apache-2.0", True),
        ("BUSL-1.1 OR (MIT AND SSPL-1.0)", False),
        # They ask for nothing: a disclaimer, a grant of patents, an exception.
        ("Apache-2.0 AND LicenseRef-scancode-warranty-disclaimer", True),
        ("BSD-3-Clause AND LicenseRef-scancode-google-patent-license-webm", True),
        ("LicenseRef-scancode-warranty-disclaimer", False),
    ):
        assert shareable(expression) == shown, expression


def test_a_notice_behind_an_include_guard(tmp_path: Path) -> None:
    # mumble-voip/mumble, 3rdparty/pulseaudio/pulse/def.h
    notice = """/***
  This file is part of PulseAudio.

  Copyright 2004-2006 Lennart Poettering

  PulseAudio is free software; you can redistribute it and/or modify
  it under the terms of the GNU Lesser General Public License as published
  by the Free Software Foundation; either version 2.1 of the License,
  or (at your option) any later version.
***/
"""
    (tmp_path / "LICENSE").write_text(_text("bsd-new"), encoding="utf-8")
    for name, guard, read in (
        ("a.h", "#ifndef foodefhfoo\n#define foodefhfoo\n\n", True),
        ("b.h", "#pragma once\n", True),
        ("c.h", "#if !defined(C_H)\n#define C_H 1\n", True),
        ("d.h", "#ifndef D_H\n#define VERSION\n", False),  # not a guard: code has begun
    ):
        (tmp_path / name).write_text(guard + notice + "int f(void);\n")
        found = resolve_tree(tmp_path)[name]
        assert (found.level, found.expression == "LGPL-2.1-or-later") == ("AC"[not read], read)
        assert found.notices == (("Copyright 2004-2006 Lennart Poettering",) if read else ())


def test_a_manifest_does_not_lift_the_license_around_it(tmp_path: Path) -> None:
    # firecrawl/firecrawl: AGPL-3.0, and `"license": "ISC"` as `npm init` wrote it in apps/api.
    (tmp_path / "LICENSE").write_text(_text("agpl-3.0"), encoding="utf-8")
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "package.json").write_text('{"name": "api", "license": "ISC"}')
    (tmp_path / "api" / "a.ts").write_text("export const a = 1;\n")
    api = resolve_tree(tmp_path)["api/a.ts"]
    assert (api.level, api.conflict, permissive(api.expression)) == ("C", True, False)
    assert api.expression == "ISC AND AGPL-3.0-only"
    # A vendored package is another project's, and its manifest names its own license.
    copy = tmp_path / "node_modules" / "left-pad"
    copy.mkdir(parents=True)
    (copy / "package.json").write_text('{"name": "left-pad", "license": "MIT"}')
    (copy / "index.js").write_text("module.exports = 1;\n")
    assert resolve_tree(tmp_path)["node_modules/left-pad/index.js"].expression == "MIT"
    # zed-industries/zed: the licenses of all its crates are at the root, so a crate's own word
    # that it is Apache-2.0 has the text behind it.
    (tmp_path / "LICENSE-APACHE").write_text(_text("apache-2.0"), encoding="utf-8")
    (tmp_path / "api" / "package.json").write_text('{"name": "api", "license": "Apache-2.0"}')
    assert resolve_tree(tmp_path)["api/a.ts"].expression == "Apache-2.0"


def test_manifest_beside_a_permissive_license_file() -> None:
    mit = _Scope(0, "MIT", (Evidence("license_file", "LICENSE", "MIT"),))
    for declared, clear in (
        ("BUSL-1.1", False),
        ("GPL-3.0-only", False),
        ("Apache-2.0", True),
        ("LicenseRef-scancode-unknown", True),  # `UNLICENSED`
        ("MIT AND LicenseRef-scancode-free-unknown", True),
    ):
        manifest = _Scope(0, declared, (Evidence("manifest", "package.json", declared),))
        assert permissive(_resolve(None, mit, manifest).expression) == clear
