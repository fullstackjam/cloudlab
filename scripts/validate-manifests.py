#!/usr/bin/env python3
"""Render every root and HelmRelease; validate using built-in and actual CRD schemas."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import urllib.request
import yaml

# CRD enums may contain a bare '='; Kubernetes YAML accepts this scalar.
yaml.SafeLoader.add_constructor(
    "tag:yaml.org,2002:value", lambda loader, node: loader.construct_scalar(node)
)

ROOT = Path(__file__).resolve().parents[1]


def run(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True)


with tempfile.TemporaryDirectory(prefix="cloudlab-validate-") as directory:
    work = Path(directory)
    manifests = {}
    objects = []
    for source in sorted(ROOT.rglob("kustomization.yaml")):
        if any(part.startswith(".") for part in source.relative_to(ROOT).parts):
            continue
        name = str(source.parent.relative_to(ROOT))
        rendered = run("kustomize", "build", str(source.parent))
        resources = [obj for obj in yaml.safe_load_all(rendered) if obj]
        settings = yaml.safe_load((ROOT / "infra/flux/settings.yaml").read_text())[
            "data"
        ]
        substitutes = (
            name == "apps"
            or name.startswith("apps/")
            or name == "platform"
            or (name.startswith("platform/") and name != "platform/traefik/crds")
        )
        for index, obj in enumerate(resources):
            annotations = obj.get("metadata", {}).get("annotations") or {}
            serialized = yaml.safe_dump(obj)
            if (
                substitutes
                and annotations.get("kustomize.toolkit.fluxcd.io/substitute") != "disabled"
            ):
                resources[index] = yaml.safe_load(
                    subprocess.check_output(
                        ["flux", "envsubst", "--strict"],
                        input=serialized,
                        text=True,
                        env={"PATH": os.environ["PATH"], **settings},
                    )
                )
        rendered = yaml.safe_dump_all(resources)
        if any(obj.get("kind") == "Secret" for obj in resources):
            for obj in resources:
                if obj.get("kind") != "Secret":
                    continue
                metadata = obj.get("sops") or {}
                if not metadata.get("age") or not metadata.get("mac"):
                    raise ValueError(
                        f"{obj['metadata']['name']}: missing SOPS age metadata"
                    )
                for field in ("data", "stringData"):
                    for key, value in obj.get(field, {}).items():
                        if not isinstance(value, str) or not value.startswith("ENC["):
                            raise ValueError(
                                f"{obj['metadata']['name']}: unencrypted field {field}.{key}"
                            )
                        # Check the Kubernetes schema with a value valid for both data and stringData.
                        obj[field][key] = ""
                del obj["sops"]
            rendered = yaml.safe_dump_all(resources)
        manifests[name] = rendered
        objects.extend(resources)
        print(f"Kustomize: {name}", flush=True)
    # Export only: no kubeconfig, API server or cluster mutation.
    manifests["flux-controllers"] = run("flux", "install", "--export")
    # Component entry points also occur inside the platform/apps aggregate.
    objects = list(
        {
            (
                obj["apiVersion"],
                obj["kind"],
                obj["metadata"].get("namespace"),
                obj["metadata"]["name"],
            ): obj
            for obj in objects
        }.values()
    )
    repos = {
        obj["metadata"]["name"]: obj["spec"]["url"]
        for obj in objects
        if obj and obj.get("kind") == "HelmRepository"
    }
    for obj in objects:
        if not obj or obj.get("kind") != "HelmRelease":
            continue
        spec = obj["spec"]
        chart = spec["chart"]["spec"]
        name = obj["metadata"]["name"]
        values = work / f"{name}-values.yaml"
        values.write_text(yaml.safe_dump(spec.get("values", {})))
        # Pull the pinned chart including its packaged dependencies.
        subprocess.run(
            [
                "helm",
                "pull",
                chart["chart"],
                "--repo",
                repos[chart["sourceRef"]["name"]],
                "--version",
                chart["version"],
                "--destination",
                directory,
            ],
            check=True,
        )
        archive = work / f"{chart['chart']}-{chart['version']}.tgz"
        manifests[f"helm-{name}"] = run(
            "helm",
            "template",
            name,
            str(archive),
            "--namespace",
            obj["metadata"]["namespace"],
            "--kube-version",
            "1.34.1",
            "--api-versions",
            "gateway.networking.k8s.io/v1",
            "--include-crds",
            "-f",
            str(values),
        )
        print(f"Helm: {name} ({chart['chart']} {chart['version']})", flush=True)
    # Use the schemas shipped with the exact Gateway, Flux and Helm CRDs.
    for rendered in manifests.values():
        for obj in yaml.safe_load_all(rendered):
            if not obj or obj.get("kind") != "CustomResourceDefinition":
                continue
            spec = obj["spec"]
            for version in spec["versions"]:
                schema = version.get("schema", {}).get("openAPIV3Schema")
                if schema:
                    target = (
                        work
                        / spec["group"]
                        / f"{spec['names']['kind'].lower()}_{version['name']}.json"
                    )
                    target.parent.mkdir(exist_ok=True)
                    target.write_text(json.dumps(schema))
    # The community standalone bundle omits CRDs. Use Kubernetes' own pinned
    # API definition instead of skipping these resources.
    with urllib.request.urlopen(
        "https://raw.githubusercontent.com/kubernetes/kubernetes/v1.34.1/api/openapi-spec/swagger.json",
        timeout=60,
    ) as response:
        definitions = json.load(response)["definitions"]

    def convert_openapi(node):
        # Match standalone schema conversion: Go API fields may serialize null.
        if isinstance(node, dict):
            for value in list(node.values()):
                convert_openapi(value)
            if isinstance(node.get("type"), str):
                node["type"] = [node["type"], "null"]
            if "properties" in node:
                node.setdefault("additionalProperties", False)
        elif isinstance(node, list):
            for value in node:
                convert_openapi(value)

    convert_openapi(definitions)
    crd_schema = {
        "$ref": "#/definitions/io.k8s.apiextensions-apiserver.pkg.apis.apiextensions.v1.CustomResourceDefinition",
        "definitions": definitions,
    }
    target = work / "apiextensions.k8s.io" / "customresourcedefinition_v1.json"
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(crd_schema))
    for index, (name, rendered) in enumerate(manifests.items()):
        path = work / f"rendered-{index}.yaml"
        path.write_text(rendered)
        print(f"Validate: {name}", flush=True)
        subprocess.run(
            [
                "kubeconform",
                "-strict",
                "-summary",
                "-kubernetes-version",
                "1.34.0",
                "-schema-location",
                "default",
                "-schema-location",
                str(
                    work
                    / "{{.Group}}"
                    / "{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
                ),
                str(path),
            ],
            check=True,
        )
print("All Kustomize roots, Helm charts and CRD schemas: OK")
