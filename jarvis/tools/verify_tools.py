"""A tool for checking that a feature actually works.

Running a program and watching it not crash is not verification. This tool
asks for a script that *exercises* what was built and *fails* if it is broken,
runs it, and reports exactly what it printed.
"""

from __future__ import annotations

from typing import Any

from ..brain import verify as verifymod
from .base import CAUTIOUS, Tool, ToolContext, ToolResult


class VerifyFeature(Tool):
    name = "verify_feature"
    description = (
        "Prove that something you built actually works, by running a short Python "
        "script that exercises it and exits non-zero if it is broken. Use this after "
        "building a feature, before telling the user it works. The script must call "
        "the thing - import the module and call the function, or use the web app's "
        "test client to post the form. Starting a program and seeing it not crash is "
        "not verification and does not count. Print what failed, then exit non-zero."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "script": {
                "type": "string",
                "description": (
                    "Python that exercises the feature. Exit 0 if it works, non-zero "
                    "with an explanation if not. Example for a web login:\n"
                    "import importlib.util, sys\n"
                    "spec = importlib.util.spec_from_file_location('a', 'app.py')\n"
                    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
                    "m.app.config['TESTING'] = True\n"
                    "c = m.app.test_client()\n"
                    "c.post('/register', data={'username':'u','email':'e@x.com','password':'pw123456'})\n"
                    "r = c.post('/login', data={'username':'u','password':'pw123456'})\n"
                    "sys.exit(0 if r.status_code < 500 else 1)"
                ),
            },
            "what": {
                "type": "string",
                "description": "One line: which feature this proves.",
            },
        },
        "required": ["script"],
    }

    def risk(self, args):
        return CAUTIOUS

    def preview(self, args):
        return f"verify: {args.get('what') or 'the change works'}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        script = str(args.get("script") or "")
        if not script.strip():
            return ToolResult.error("script is required")
        passed, output = verifymod.run_acceptance(script, ctx.project_root)
        label = str(args.get("what") or "the change")
        if passed:
            return ToolResult(
                ok=True,
                content=f"VERIFIED: {label}\n{output or '(no output; exited 0)'}",
                summary=f"verified {label}",
            )
        return ToolResult(
            ok=False,
            content=(
                f"NOT VERIFIED: {label}\nThe check failed:\n{output}\n\n"
                "This is real: the feature does not work. Fix it, then run the check again."
            ),
            summary=f"{label} failed verification",
        )


TOOLS = [VerifyFeature()]
