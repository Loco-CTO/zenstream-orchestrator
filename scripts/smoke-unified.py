import argparse
import http.cookiejar
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def smoke(args, tmp):
    media = tmp / "media"
    metadata = tmp / "metadata"
    media.mkdir()
    metadata.mkdir()
    empty = tmp / "empty.env"
    empty.touch()
    project = "zencheck" + secrets.token_hex(6)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            ("COMPOSE_", "ZENSTREAM_", "ORCHESTRATOR_", "CORS_", "FFMPEG_", "FFPROBE_")
        )
    }
    env.update(
        SECRET_KEY=secrets.token_urlsafe(36),
        LIBRARY_PATH=str(media),
        METADATA_PATH=str(metadata),
        ZENSTREAM_WEB_CONTEXT=str(args.web.resolve()),
        ZENSTREAM_PORT="0",
    )
    command = [
        "docker",
        "compose",
        "--env-file",
        str(empty),
        "-p",
        project,
        "-f",
        "docker-compose.yml",
        "-f",
        "compose.unified.yml",
    ]
    if args.release:
        command[-4:] = ["-f", "compose.server.yaml"]
    if args.images:
        override = tmp / "images.json"
        override.write_text(
            json.dumps(
                {
                    "services": {
                        name: {"image": image}
                        for name, image in zip(("orchestrator", "player"), args.images)
                    }
                }
            )
        )
        command.extend(["-f", str(override)])

    def compose(*params):
        return subprocess.check_output(
            [*command, *params], env=env, cwd=ROOT, text=True
        ).strip()

    services = json.loads(compose("config", "--format", "json"))["services"]
    check(
        not any(services[key].get("ports") for key in ("player", "orchestrator")),
        "Internal port exposed",
    )
    mounts = {v["target"]: v for v in services["orchestrator"]["volumes"]}
    check(
        mounts["/media"]["read_only"] and not mounts["/app/sqlite"].get("read_only"),
        "Incorrect bind permissions",
    )
    check(
        all(m["bind"]["create_host_path"] is False for m in mounts.values()),
        "Unexpected automatic mount creation",
    )
    if args.previous_api:
        prior = tmp / "prior.json"
        prior.write_text(
            json.dumps({"services": {"orchestrator": {"image": args.previous_api}}})
        )
        command.extend(["-f", str(prior)])
    try:
        compose(
            "up",
            "--wait",
            "--wait-timeout",
            "240",
            "--no-build" if args.images else "--build",
        )
        origin = "http://" + compose("port", "gateway", "8080")
        client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

        def get(path, body=None, method=None):
            request = urllib.request.Request(
                origin + path,
                data=None if body is None else json.dumps(body).encode(),
                method=method,
                headers={"Origin": origin, "Content-Type": "application/json"},
            )
            with client.open(request, timeout=30) as result:
                return result.read().decode()

        def api(path, body=None, method=None):
            return json.loads(get("/api/" + path, body, method))

        def ready():
            for _ in range(60):
                try:
                    if json.loads(get("/health/ready"))["status"] == "ok":
                        return
                except OSError:
                    pass
                time.sleep(1)
            raise RuntimeError("Gateway readiness timeout")

        ready()
        print("Testing", origin, flush=True)
        check(
            "window.location.origin" in get("/runtime-config.js"),
            "Player points to a separate origin",
        )
        config = api("config")
        check(
            config["apiVersion"] == 2 and config["catalog"] and config["playback"],
            "Client discovery failed",
        )
        check("publicWebUrl" in api("config/public-web-url"), "Missing mobile web URL")
        if args.desktop:
            subprocess.run(
                [
                    "node",
                    "-e",
                    "require('./src/server-address.cjs').checkServerAddress(process.argv[1]).catch(e=>{console.error(e);process.exit(1)})",
                    origin,
                ],
                cwd=args.desktop,
                check=True,
            )
            print("Desktop discovery passed")
        check(api("setup/status")["claimRequired"], "Expected fresh installation")
        payload = {
            "code": (metadata / ".zenstream-setup-code").read_text(),
            "username": "owner",
            "password": secrets.token_urlsafe(24),
        }
        api("setup/claim", payload)
        api(
            "admin/libraries",
            {"name": "Fixture", "directory": "/media", "type": "movies"},
        )
        api("admin/setup/complete", {})
        invite = api("admin/invites", {"libraryIds": [api("admin/libraries")[0]["id"]]})
        viewer = {"username": "viewer", "password": secrets.token_urlsafe(24)}
        api("user/register", {"invite": invite["token"], **viewer})
        if args.previous_api:
            # Phase 5 registration did not populate access_expires_at.
            api("auth/browser-login", viewer)
        offline = api("offline/capabilities")
        check(offline["contractVersion"] == "offline-v1", "Missing offline contract")
        if args.previous_api:
            revision = api("admin/settings")["revision"]
            api(
                "admin/settings",
                {"revision": revision, "settings": {"neteaseLyrics": False}},
                "PATCH",
            )
        else:
            # Registration signs the viewer in. Restore the owner session before
            # exercising an administrator-only endpoint.
            check(
                api(
                    "admin/login",
                    {"username": payload["username"], "password": payload["password"]},
                )["username"]
                == payload["username"],
                "Administrator sign-in failed",
            )
            api("admin/metadata/providers/netease", {"enabled": True}, "PUT")
        marker = metadata / ".zenstream-instance"
        identity = marker.read_text().strip()
        check(identity, "Missing server identity")
        check(identity == offline["serverInstanceId"], "Client identity mismatch")
        if args.previous_api:
            del command[-2:]
        env["ZENSTREAM_EXPECTED_INSTANCE_ID"] = identity
        compose(
            "up",
            "--wait",
            "--wait-timeout",
            "240",
            "--no-build",
            "--force-recreate",
            "--no-deps",
            "orchestrator",
        )
        ready()
        check(api("admin/profile")["username"] == "owner", "Session lost")
        check(
            api("setup/status")["state"] == "ready"
            and marker.read_text().strip() == identity,
            "Identity or setup changed",
        )
        plugins = api("admin/metadata/plugins")["plugins"]
        netease = next(plugin for plugin in plugins if plugin["id"] == "netease")
        check(netease["enabled"] == (not args.previous_api), "Provider setting lost")
        check(
            any(item["name"] == "Fixture" for item in api("admin/libraries")),
            "Library lost",
        )
        check(
            "jobs" in api("admin/downloads")
            and "plugins" in api("admin/metadata/plugins"),
            "Management unavailable",
        )
        for path, prefix in [
            ("/", "/_next/"),
            ("/admin/", "/web/_next/"),
            ("/web/login/", "/web/_next/"),
            ("/admin/downloads/", "/web/_next/"),
        ]:
            html = get(path)
            script = re.search('src="(' + prefix + '[^"]+\\.js[^"]*)"', html)
            check(
                script and not get(script[1]).lstrip().startswith("<"),
                "Missing JavaScript for " + path,
            )
        check(
            api("offline/capabilities")["serverInstanceId"] == identity,
            "Offline profile or user session lost",
        )
        if args.browser:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page()
                page.goto(origin + "/")
                page.wait_for_function(
                    "window.__ZENSTREAM_RUNTIME_CONFIG__?.orchestratorUrl === location.origin"
                )
                page.goto(origin + "/admin/")
                page.wait_for_url("**/admin/login/")
                page.locator('[placeholder="Username"]').fill("owner")
                page.locator('[placeholder="Password"]').fill(payload["password"])
                with page.expect_response(origin + "/api/admin/login") as login:
                    page.get_by_role("button", name="Sign in", exact=True).click()
                check(login.value.ok, "Browser login failed")
                page.wait_for_url("**/admin/")
                page.get_by_role("link", name="Downloads", exact=True).first.click()
                page.get_by_text("No preparations on this page.").wait_for()
                browser.close()
                print("Player and administrator browser checks passed")
        if args.release:
            check(
                json.loads(get("/zenstream-web.json"))["apiVersion"] == 2,
                "Wrong player",
            )
            compose(
                "up",
                "-d",
                "--no-build",
                "--no-deps",
                "--force-recreate",
                "--wait",
                "player",
            )
            check(
                api("admin/profile")["username"] == "owner",
                "Web replacement lost session",
            )
            check("/_next/" in get("/"), "Web replacement unavailable")
        print("Unified deployment and restart passed")
    finally:
        compose("down", "--volumes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--previous-api",
        help="Seed data with a Phase 5 image before switching to the candidate",
    )
    parser.add_argument("--release", action="store_true")
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--desktop", type=Path)
    parser.add_argument("--web", required=True, type=Path)
    parser.add_argument("--images", nargs=2, metavar=("API", "WEB"))
    args = parser.parse_args()
    if args.release and not args.images:
        parser.error("release smoke requires --images")
    if args.previous_api and not args.images:
        parser.error("--previous-api requires --images")
    with tempfile.TemporaryDirectory(prefix="zencheck-") as directory:
        smoke(args, Path(directory))
