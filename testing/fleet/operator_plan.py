"""Private operator-mode manifests, network boundaries and stop attestations."""

from copy import deepcopy
import json
from pathlib import Path
import re
from secrets import token_hex
import subprocess
import sys
from uuid import UUID, uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from plan import mount, publish
from report import check, emit, fleet, run, stage
from resize import configure as configure_listeners, replace, upstream

RUNTIME = "/run/schemii"
SINGLE = "pi-single"
STANDALONE = "schemii-pi-single"


def certificate(root, subject, authority=False):
    key = root / f"{subject}.key"
    csr = root / f"{subject}.csr"
    cert = root / f"{subject}.crt"
    command = [
        "openssl",
        "req",
        "-new",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:P-256",
        "-nodes",
        "-subj",
        f"/CN={subject}",
        "-keyout",
        str(key),
    ]
    if authority:
        command.extend(
            [
                "-x509",
                "-days",
                "1",
                "-addext",
                "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext",
                "keyUsage=critical,keyCertSign",
                "-addext",
                "subjectKeyIdentifier=hash",
                "-out",
                str(cert),
            ]
        )
    else:
        command.extend(["-out", str(csr)])
    subprocess.run(command, check=True, capture_output=True)
    if not authority:
        ext = root / f"{subject}.ext"
        ext.write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n"
            f"subjectAltName=DNS:{subject}\nextendedKeyUsage=serverAuth\n"
        )
        raw = subprocess.run(
            [
                "openssl",
                "x509",
                "-req",
                "-days",
                "1",
                "-in",
                str(csr),
                "-CA",
                str(root / "issuer.crt"),
                "-CAkey",
                str(root / "issuer.key"),
                "-set_serial",
                "0x" + token_hex(16),
                "-extfile",
                str(ext),
            ],
            capture_output=True,
            check=True,
        ).stdout
        publish(cert, raw.decode())
        publish(root / f"{subject}.pem", key.read_text())
        for path in (csr, ext, key):
            path.unlink()


def proxy(name):
    return f"""pid /tmp/nginx.pid;
worker_processes 1;
error_log /dev/stderr warn;
events {{ worker_connections 1024; }}
http {{
    access_log off;
    client_body_temp_path /tmp/body;
    proxy_temp_path /tmp/proxy;
    fastcgi_temp_path /tmp/fastcgi;
    uwsgi_temp_path /tmp/uwsgi;
    scgi_temp_path /tmp/scgi;
    server {{
        listen 4097 ssl;
        ssl_certificate /tls/cert.pem;
        ssl_certificate_key /tls/key.pem;
        ssl_protocols TLSv1.2 TLSv1.3;
        client_max_body_size 20m;
        location / {{
            proxy_pass http://{name}:4097;
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_request_buffering off;
            proxy_buffering off;
            proxy_next_upstream off;
            proxy_read_timeout 900s;
        }}
    }}
}}
"""


def tls(root, data, spec):
    # The apps have no route to a cleartext listener. Each terminator shares
    # one isolated network with exactly one Node process.
    services = spec["services"]
    template = services["ingress-0"]
    endpoints = {route: "schemii-pi-" + UUID(route).hex for route in data["pi"]}
    routes = {key: f"https://{name}:4097" for key, name in endpoints.items()}
    replace(root / "pi/routes.json", json.dumps(routes))
    single = services[SINGLE] = deepcopy(services["pi-0"])
    del single["environment"]["SCHEMII_PI_ROUTE_ID"]
    single["healthcheck"]["test"] = [
        "CMD",
        "node",
        "--input-type=module",
        "-e",
        "import {readFileSync} from 'node:fs';"
        "const token=readFileSync(process.env.SCHEMII_PI_PASSWORD_FILE,'utf8').trim();"
        "const r=await fetch('http://127.0.0.1:4097/health',{headers:{Authorization:'Bearer '+token}});"
        "if(!r.ok||(await r.json()).status!=='ok') process.exit(1)",
    ]
    certificate(root, "issuer", True)
    publish(root / "trust.pem", (root / "issuer.crt").read_text())
    for index, alias in enumerate([*endpoints.values(), STANDALONE]):
        name = SINGLE if alias == STANDALONE else f"pi-{index}"
        certificate(root, alias)
        conf = root / f"{name}.conf"
        publish(conf, proxy(name))
        network = "private-" + name
        spec["networks"][network] = dict(internal=True, labels=template["labels"])
        services[name]["networks"] = [network]
        services["tls-" + name] = {
            **{
                key: value
                for key, value in template.items()
                if key not in {"ports", "command"}
            },
            "networks": {network: {}, "ai-runtime": {"aliases": [alias]}},
            "entrypoint": ["nginx", "-g", "daemon off;"],
            "volumes": [
                mount(conf, "/etc/nginx/nginx.conf"),
                mount(root / f"{alias}.crt", "/tls/cert.pem"),
                mount(root / f"{alias}.pem", "/tls/key.pem"),
            ],
        }
    (root / "issuer.key").unlink()


def singleton(root, data, epoch):
    payload = {
        key: data[key] for key in ("deployment_id", "policy_version", "key_version")
    }
    replace(root / "singleton.json", json.dumps(dict(payload, epoch=epoch)))


def applications(root, data, spec):
    services = spec["services"]
    for i, app in enumerate(data["apps"]):
        name = f"app-{i}"
        app["roles"].append("capacity")
        info = json.loads((root / name).read_bytes())
        info.update(
            epoch=2,
            roles=app["roles"],
            discovery=dict(
                ingress="schemii-ingress",
                owner="schemii-route-" + UUID(app["route_id"]).hex,
            ),
        )
        replace(root / name, json.dumps(info))
        service = services[name]
        env = service["environment"]
        del env["SCHEMII_PRIVATE_REHEARSAL"]
        service["volumes"].append(mount(root / "trust.pem", RUNTIME + "/trust.pem"))
        env.update(
            SCHEMII_SERVING_PROFILE="cluster", SSL_CERT_FILE=RUNTIME + "/trust.pem"
        )
    single = services["app-single"] = deepcopy(services["app-0"])
    env = single["environment"]
    del env["SCHEMII_PI_DIRECTORY"]
    env.update(
        SCHEMII_SERVING_PROFILE="single",
        SCHEMII_PI_PROTOTYPE_URL=f"https://{STANDALONE}:4097",
        SCHEMII_METADATA_DSN=env["SCHEMII_METADATA_DSN"].replace(
            "_ordinary", "_single"
        ),
        SCHEMII_METADATA_PASSWORD_FILE="/run/secrets/metadata_single",
    )
    secret = root / "secrets/metadata_single"
    publish(secret, token_hex(24))
    singleton(root, data, 1)
    single["networks"]["app-ingress"]["aliases"] = [
        "schemii-route-" + UUID(data["single_route"]).hex
    ]
    keep = {
        "/etc/schemii/schemii.toml",
        RUNTIME + "/trust.pem",
        "/run/secrets/account_setup_token",
        "/run/secrets/metadata_encryption_key",
        "/run/secrets/opencode_password",
    }
    single["volumes"] = [v for v in single["volumes"] if v["target"] in keep]
    single["volumes"].extend(
        [
            mount(secret, env["SCHEMII_METADATA_PASSWORD_FILE"]),
            mount(root / "singleton.json", RUNTIME + "/fleet.json"),
        ]
    )


def configure(root, data):
    source = root / "compose.json"
    spec = json.loads(source.read_bytes())
    configure_listeners(root, data, spec)
    data.update(epoch=2, single_route=str(uuid4()))
    applications(root, data, spec)
    tls(root, data, spec)
    replace(root / "fleet.json", json.dumps(data))
    replace(
        root / "backends/active.conf",
        upstream(data, [-1], token_hex(16), starting=True),
    )
    publish(root / "backends/gate.conf", "")
    nginx = root / "nginx.conf"
    template = nginx.read_text()
    check(template.count("listen 8443 ssl;") == 1, "listener_shape")
    replace(
        nginx,
        template.replace(
            "listen 8443 ssl;",
            "listen 8443 ssl;\n        include /run/schemii/backends/gate.conf;",
        ),
    )
    script = root / "transition.py"
    publish(script, Path(__file__).with_name("transition.py").read_text())
    spec["services"]["upgrade"]["volumes"].append(mount(script, "/fleet/transition.py"))
    replace(source, json.dumps(spec), 0o400)


def stopped(data, target, token, expected_image, prior, rows):
    check(target in {"cluster", "single"}, "unknown_transition")
    names = (
        ["app-single"]
        if target == "cluster"
        else [f"app-{i}" for i in range(len(data["apps"]))]
    )
    retired = {}
    for row in rows:
        launch, name, ident, image, status, exit_code, oom = row.split()
        check(launch == token, "unowned_stop")
        if not name.startswith("app-"):
            continue
        check(
            name in names
            and name not in retired
            and image == expected_image
            and re.fullmatch("sha256:[a-f0-9]{64}", image)
            and re.fullmatch("[a-f0-9]{64}", ident),
            "unverified_identity",
        )
        check(
            status == "exited" and exit_code in ("0", "143") and oom == "false",
            "unverified_stop",
        )
        retired[name] = dict(
            name=name,
            container=ident,
            image=image[7:],
            status=status,
            exit=int(exit_code),
        )
    check(
        set(names) == retired.keys()
        and len(set(prior)) == len(names)
        and sorted(prior) == sorted(r["container"] for r in retired.values()),
        "missing_departure",
    )
    return dict(
        deployment_id=data["deployment_id"],
        epoch=1 if target == "cluster" else 2,
        proof=str(uuid4()),
        stopped=[retired[name] for name in names],
    )


def main(action, directory, *args):
    root = Path(directory)
    data = fleet(root / "fleet.json")
    stage("profile-" + action)
    if action == "configure":
        configure(root, data)
    elif action == "return":
        singleton(root, data, 3)
    elif action == "stopped":
        target, image, *prior = args
        receipt = stopped(data, target, root.name, image, prior, sys.stdin)
        publish(root / "evidence" / f"stopped-{target}.json", json.dumps(receipt))
        emit(sourceEpoch=receipt["epoch"], stopped=len(prior), confirmed=True)
    else:
        check(False, "unknown_action")


if __name__ == "__main__":
    run(main)
