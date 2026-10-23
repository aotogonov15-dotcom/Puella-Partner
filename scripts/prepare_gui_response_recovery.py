"""未承認の操作別source差分templateを生成する。import/適用/実identity取得は行わない。"""

import argparse
import ast
import difflib
from hashlib import sha256
import json
from pathlib import Path


TRIAL_ID = "ef41901802e24a428f1eab65feac2660"
TRIAL_ROOT = r"C:\onseiAi\PuellaPartner-NormalGui-20261024-Response01"
SOURCE = "app/smoke/scoped_activation.py"
INSTRUCTIONS_SHA256 = "a925b628862460b82808e5b64ce637c6e5ce94692e14bc9e32d5c6920ac59fa8"
SCOPE = '''ScopedTrialConditions(
    trial_id="ef41901802e24a428f1eab65feac2660",
    root=r"C:\\onseiAi\\PuellaPartner-NormalGui-20261024-Response01",
    authorization_id="candidate:ef41901802e24a428f1eab65feac2660",
    instructions_sha256="a925b628862460b82808e5b64ce637c6e5ce94692e14bc9e32d5c6920ac59fa8",
    credentials=CredentialSelection("<TRUSTED_PROJECT_ID>", "<TRUSTED_KEY_SELECTION_ID>"),
    credential_sha256="<TRUSTED_CREDENTIAL_SHA256>",
    conditions_revision="live-trial-offline-identity-pin-20261022-r1",
    not_before="<APPROVED_T0_UTC>",
    expires_at="<APPROVED_T0_PLUS_TWO_HOURS_UTC>",
    wire=ResponsesWirePlan(4096, 60.0),
    api="responses",
    request_format="text-only-responses",
    max_requests=1,
    configuration_revision="normal-gui-one-send-20261023-r1",
    credential_source="windows-user-environment:OPENAI_API_KEY",
    windows_user_identity="<TRUSTED_WINDOWS_USER_SID>",
)'''


def candidate_sources(source):
    """Return review data only. Placeholder SID/digest/window cannot pass the real parser."""
    tree = ast.parse(source)
    pins = {node.target.id: node for node in tree.body if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name) and node.target.id in {"_APPROVED_SCOPE", "_APPROVED_OPERATIONS"}}
    if (set(pins) != {"_APPROVED_SCOPE", "_APPROVED_OPERATIONS"}
            or ast.literal_eval(pins["_APPROVED_SCOPE"].value) is not None
            or ast.unparse(pins["_APPROVED_OPERATIONS"].value) != "frozenset()"):
        raise ValueError("exact closed source required")
    lines = source.splitlines(keepends=True)
    candidates = {}
    for operation in ("initialize", "issue", "resume"):
        changed = list(lines)
        for name, value in (("_APPROVED_SCOPE", SCOPE),
                            ("_APPROVED_OPERATIONS", f"frozenset({{{operation!r}}})")):
            node = pins[name]
            changed[node.lineno - 1:node.end_lineno] = [f"{name}: {ast.unparse(node.annotation)} = {value}\n"]
        # Replacements are line-local; the inserted scope string is one list element.
        text = "".join(changed)
        parsed = ast.parse(text)
        original_rest = [node for node in tree.body if node not in pins.values()]
        changed_rest = [node for node in parsed.body if not (isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name) and node.target.id in pins)]
        if [ast.dump(node) for node in original_rest] != [ast.dump(node) for node in changed_rest]:
            raise ValueError("changes outside the two source pins")
        candidates[operation] = text
    return candidates


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    repo = Path(__file__).resolve().parents[1]
    source = (repo / SOURCE).read_text(encoding="utf-8")
    candidates = candidate_sources(source)
    output = Path(args.output).resolve()
    if not output.is_relative_to(repo / "outputs"):
        parser.error("new outputs directory required")
    output.mkdir()  # Never adopt or overwrite a previous artifact directory.
    manifest = dict(kind="review-only-unfilled-template", real_api_authorized=False,
        trial_id=TRIAL_ID, root=TRIAL_ROOT, source_sha256=sha256(source.encode()).hexdigest(),
        target=SOURCE, operations={})
    for operation, candidate in candidates.items():
        patch = "".join(difflib.unified_diff(source.splitlines(True), candidate.splitlines(True),
            fromfile="a/" + SOURCE, tofile="b/" + SOURCE))
        name = operation + ".patch.in"
        with (output / name).open("x", encoding="utf-8", newline="\n") as file:
            file.write(patch)
        manifest["operations"][operation] = dict(file=name, sha256=sha256(patch.encode()).hexdigest())
    with (output / "manifest.json").open("x", encoding="utf-8") as file:
        json.dump(manifest, file, indent=2)
    print(json.dumps(dict(review_only=True, filled_pin=False, operations=list(candidates))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
