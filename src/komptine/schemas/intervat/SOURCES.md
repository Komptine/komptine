# Intervat XML schemas (SPF Finances)

The official schemas of the Intervat XML files komptine writes, vendored unchanged so that every
file is validated offline before anyone uploads it (`komptine.intervat`, `xmlschema` in sandbox
mode: nothing is fetched). Each `.xsd` was extracted from the archive published on the SPF
Finances "documentation technique" page,
<https://finances.belgium.be/fr/E-services/Intervat/documentation-technique>, on 2026-10-26.
`tests/test_intervat.py` pins the hashes below: replace a schema only from a newer official
archive, and update this file in the same commit.

| Schema | Archive (download URL) | Archive SHA-256 | Schema SHA-256 |
|---|---|---|---|
| `NewTVA-in_v0_9.xsd` — periodic VAT return | `https://finances.belgium.be/sites/default/files/downloads/NewTVA-in_v0_9-20231231.zip` | `4c07e5a0add31b670121c1696c85e6afcc0120ba050b8362c193cf96ef727ead` | `af24ea50d0d92beff6ef10be80b94a2b0f3699eff1433714c1d250cc741ea43b` |
| `NewLK-in_v0_9.xsd` — annual client listing | `https://finances.belgium.be/sites/default/files/downloads/NewLK-in_v0_9.zip` | `4ecbbfdd2253b65090aa9e72a8cf700f865ccf24ce5a8d9d80ebf47dcc2abaae` | `ea0bdb1bf2c8f12171d077919e6a2209352bdc265b095ce90d0a0be1c8b714e0` |
| `NewICO-in_v0_9.xsd` — intra-community listing | `https://finances.belgium.be/sites/default/files/downloads/NewICO-in_v0_9.zip` | `429804d2cc6ecbc92f1b83c21eea1f2dd976b1ad86236e23bf63f55e1e5886ea` | `10989feaa31a5a9a54664d317ac353cf3df0edb3e4a70ff520e6386ed4c53d20` |
| `IntervatInputCommon_v0_9.xsd` — common Intervat types | `https://finances.belgium.be/sites/default/files/downloads/IntervatInputCommon_v0_9-20240703.zip` | `2b1e2f2d46e138221b1c40750ee573c7952a58e65a772587a16e5364f5bd0cd6` | `6c984643013c7b5edb6238e8034d4025f2dd7dd60e1440e149c663670274b898` |
| `IntervatIsoTypes_v0_9.xsd` — ISO types | `https://finances.belgium.be/sites/default/files/downloads/IntervatIsoTypes_v0_9-20240806.zip` | `8f443a02adcd9087015776292c24b0bbb0ca081c58ed2350ca6f6c5590cb932f` | `508cc5a5a30ed1b51b58db943ee7ad15426475e29823b8d5b12bf5ebbfada68a` |
| `commontypes_v1.xsd` — common types | `https://finances.belgium.be/sites/default/files/downloads/commontypes_v1.zip` | `97080b416d700ab78fd21a9ced3daa831fdb15104380d6d5c8ddc93510a1c1be` | `bfd68320320dd80badcd58b96b6f0fb6bed2299897a86f023f74a7af6f6670a1` |
| `isotypes_v1.xsd` — included by `commontypes_v1.xsd` | `https://financien.belgium.be/sites/default/files/downloads/isotypes_v1.zip` | `02792db66e136e3502d711ab877f7266cffb8f960329a76d31600211a2be72a1` | `9e239c1ac23b7641b8278c13ccee42ab905a2ec5bed0c19da687a4a10193a6fb` |

The two last archives name their schema `commontypes_v1 (1).xsd` and `isotypes_v1 (1).xsd`;
they are stored under the names the other schemas import.
