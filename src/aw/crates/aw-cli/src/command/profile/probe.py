"""Use the application's SDK to inspect a loaded Python function."""

import importlib
import inspect
import json
import sys
from importlib.metadata import version

from aw_sdk._profile_eval import INSTALLED_VERSION
from aw_sdk.profile_source import ProfileSource, function_code_sha256

profile = json.load(sys.stdin.buffer)
target = profile["targets"][0]
installed = version(profile["package"]["name"])
release = INSTALLED_VERSION.fullmatch(installed.strip())
if release is None:
    raise ValueError("Unsupported distribution version")
profile["package"]["versions"] = "==" + release[2]

function = importlib.import_module(target["module"])
for segment in target["qualname"].split("."):
    function = inspect.getattr_static(function, segment)
target["code_sha256"] = function_code_sha256(function)
# For a loaded module, probe also checks descriptors, receivers and call shape.
ProfileSource.probe(profile)
with open(sys.argv[1], "w", encoding="utf-8") as result:
    json.dump({"digest": target["code_sha256"], "release": release[2]}, result)
