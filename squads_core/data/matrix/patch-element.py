#!/usr/bin/env python3
"""Small changes to Element Web, served by Caddy in place of the originals.

1. Signing in with the password is enough: a new sign-in goes straight in, without Element's
   "Confirm your digital identity" step. (Element asks for it whenever the account has
   cross-signing keys, whatever its config says, and the server can't remove them.)
2. No encryption-setup banners either ("Verify this device", "Set up recovery", key storage):
   with encryption off they have nothing to do.
3. Element follows our "no encryption" setting (`io.element.e2ee.force_disable`). It reads that
   only from https://<server name>/.well-known/matrix/client, and our server name, squads.local,
   isn't an address, so Element can't fetch it there.

Run by up.sh (`squads up`) while the Element container is up, with the stack's state folder as its
argument. It copies index.html and the three files it changes out of the container into
<state>/.generated/element/, under a new bundle folder name so browsers
can't keep using cached originals, and writes the Caddy lines that serve them
(.generated/element.caddy). Every other file still comes from the Element container.

If a new Element version no longer matches, it says so, writes empty Caddy lines and Element runs
unchanged (asking for the identity check again) until this script is updated.
"""

import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent  # the compose file is beside this script
STATE = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd()  # where up.sh renders, and docker compose runs
OUT = STATE / ".generated" / "element"
SNIPPET = STATE / ".generated" / "element.caddy"
COMPOSE = ("docker", "compose", "-f", str(STACK / "docker-compose.yml"), "--project-directory", str(STATE))

# 1. In MatrixChat.postLoginSetup: behave as if there were no crypto, so no identity check and no
#    encryption setup after signing in.
SIGN_IN = (re.compile(r"(async postLoginSetup\(\)\{const (\w+)=[\w.$]+\.safeGet\(\),\w+=)Boolean\(\2\.getCrypto\(\)\);"),
           r"\g<1>!1;")
# 2. The encryption-setup banner (SetupEncryptionToast): built but never shown. The banner's key is
#    the variable holding "setupencryption"; app() puts its name in.
SETUP_TOAST = r'[\w$]+\.[\w$]+\.sharedInstance\(\)\.addOrReplaceToast\(\{key:%s,'
# 3. In WellKnownUtils.getE2EEWellKnown: without a well-known answer, encryption is off.
NO_E2EE = (re.compile(r"(function \w+\((\w+)\)\{const (\w+)=\2\.getClientWellKnown\(\);"
                      r"return null!=\3&&\3\[\w+\]\?\3\[\w+\]:null!=\3&&\3\[\w+\]\?\3\[\w+\]):null\}"),
           r"\g<1>:{default:!1,force_disable:!0}}")


def sh(*args: str) -> str:
    return subprocess.run(args, cwd=STATE, check=True, capture_output=True, text=True).stdout


def fetch(path: str) -> str:
    return sh(*COMPOSE, "exec", "-T", "element", "cat", path)


def patch(text: str, rule, what: str) -> str:
    pattern, replacement = rule
    new, count = pattern.subn(replacement, text)
    if count != 1:
        raise LookupError(f"{what}: found {count} places, expected 1")
    return new


def app(text: str) -> str:
    text = patch(text, SIGN_IN, "sign-in")
    key = re.findall(r'const (\w+)="setupencryption"', text)
    if len(key) != 1:
        raise LookupError("encryption banner: can't find its key")
    return patch(text, (re.compile(SETUP_TOAST % re.escape(key[0])), r"(e=>0)({key:" + key[0] + ","), "encryption banner")


def build() -> str:
    index = fetch("/app/index.html")
    found = re.findall(r"bundles/(\w+)/bundle\.js", index)
    if len(found) != 1:
        raise LookupError("index.html: can't tell the bundle folder")
    old = found[0]
    folder = f"/app/bundles/{old}"
    chunk = sh(*COMPOSE, "exec", "-T", "element", "sh", "-c",
               f"grep -l 'WellKnownUtils.ts\"(' {folder}/*.js").split()
    if len(chunk) != 1:
        raise LookupError("can't find the file holding WellKnownUtils")
    files = {
        "element-web-app.js": app(fetch(f"{folder}/element-web-app.js")),
        Path(chunk[0]).name: patch(fetch(chunk[0]), NO_E2EE, "encryption setting"),
    }
    bundle = fetch(f"{folder}/bundle.js")
    digest = hashlib.sha256("".join(files[k] for k in sorted(files)).encode()).hexdigest()[:8]
    new = f"{old}-sq{digest}"
    if bundle.count(old) != 1:
        raise LookupError("bundle.js: can't tell where chunks are loaded from")
    files["bundle.js"] = bundle.replace(old, new)

    shutil.rmtree(OUT, ignore_errors=True)
    (OUT / "bundles" / new).mkdir(parents=True)
    (OUT / "index.html").write_text(index.replace(f"bundles/{old}/", f"bundles/{new}/"))
    for name, text in files.items():
        (OUT / "bundles" / new / name).write_text(text)
    return f"""\t# Element with changes of ours (patch-element.py): the password is enough to
\t# sign in, no encryption banners, and new rooms aren't encrypted. Our copies live under a new bundle folder; every other
\t# file in it comes from the Element container.
\t@elementindex path / /index.html
\thandle @elementindex {{
\t\troot * /srv/element
\t\trewrite * /index.html
\t\theader Cache-Control no-cache
\t\tfile_server
\t}}
\thandle /bundles/{new}/* {{
\t\troot * /srv/element
\t\t@ours file
\t\thandle @ours {{
\t\t\tfile_server
\t\t}}
\t\thandle {{
\t\t\turi replace /bundles/{new}/ /bundles/{old}/
\t\t\treverse_proxy 127.0.0.1:8009
\t\t}}
\t}}
"""


def main() -> None:
    try:
        snippet = build()
        print("Element: patched (the password is enough to sign in; no encryption banners; new rooms aren't encrypted)")
    except (LookupError, subprocess.CalledProcessError) as e:
        snippet = ""
        shutil.rmtree(OUT, ignore_errors=True)
        OUT.mkdir(parents=True)
        print(f"WARNING: Element changed and couldn't be patched ({e}).\n"
              "  Element runs unchanged: a new sign-in asks to confirm your identity again.\n"
              "  Update patch-element.py.", file=sys.stderr)
    SNIPPET.write_text(snippet)


if __name__ == "__main__":
    main()
