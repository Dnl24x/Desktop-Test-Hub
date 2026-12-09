#!/usr/bin/env python3
"""Local-only Website Test Hub with one-way sync from the public Desktop repository."""
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse, parse_qs, quote
import argparse, io, json, os, re, shutil, stat, subprocess, sys, tempfile, threading, time, urllib.request, zipfile


def github_ssl_context():
    """Use the operating system CA stores so HTTPS verification remains enabled."""
    import ssl
    context = ssl.create_default_context()

    # On Windows, explicitly add certificates from both system stores.
    # This helps Python installations whose bundled CA configuration is incomplete.
    if hasattr(ssl, "enum_certificates"):
        pem_certs = []
        for store in ("ROOT", "CA"):
            try:
                for cert, encoding, trust in ssl.enum_certificates(store):
                    if encoding == "x509_asn":
                        pem_certs.append(ssl.DER_cert_to_PEM_cert(cert))
            except OSError:
                continue
        if pem_certs:
            context.load_verify_locations(cadata="\n".join(pem_certs))

    # Also use certifi when it is already installed; no extra package is required.
    try:
        import certifi
        context.load_verify_locations(cafile=certifi.where())
    except ImportError:
        pass
    return context

def github_download(url, timeout=90, headers=None):
    """Download GitHub content with verified TLS; use Windows Schannel as fallback."""
    request = urllib.request.Request(url, headers=headers or {"User-Agent": "Website-Test-Hub/1.4"})
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=github_ssl_context()) as response:
            return response.read()
    except Exception as python_error:
        if os.name != "nt":
            raise

        # PowerShell uses Windows Schannel and the Windows trusted-root store.
        # Certificate validation stays enabled; this is not an insecure TLS bypass.
        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        if not powershell:
            raise RuntimeError(f"Python HTTPS failed ({python_error}); PowerShell is unavailable for the Windows certificate-store fallback.") from python_error

        with tempfile.TemporaryDirectory(prefix="website_test_hub-https-") as temporary:
            output = Path(temporary) / "download.bin"
            env = os.environ.copy()
            env["WEBSITE_TEST_HUB_DOWNLOAD_URL"] = url
            env["WEBSITE_TEST_HUB_DOWNLOAD_PATH"] = str(output)
            header_lines = []
            for key, value in (headers or {"User-Agent": "Website-Test-Hub/1.4"}).items():
                safe_key = key.replace("'", "''")
                safe_value = value.replace("'", "''")
                header_lines.append(f"'{safe_key}'='{safe_value}'")
            header_map = ";".join(header_lines)
            script = (
                "$ErrorActionPreference='Stop'; "
                "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; "
                f"$headers = @{{{header_map}}}; "
                "Invoke-WebRequest -UseBasicParsing -Uri $env:WEBSITE_TEST_HUB_DOWNLOAD_URL "
                "-Headers $headers -OutFile $env:WEBSITE_TEST_HUB_DOWNLOAD_PATH"
            )
            result = subprocess.run(
                [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                capture_output=True, text=True, timeout=timeout + 15, env=env
            )
            if result.returncode != 0 or not output.is_file():
                detail = (result.stderr or result.stdout or "PowerShell download failed").strip()
                raise RuntimeError(f"Python HTTPS failed ({python_error}); Windows certificate-store fallback failed: {detail}") from python_error
            return output.read_bytes()


GITHUB_REPO = "Dnl24x/Desktop"
GITHUB_BRANCH = "main"
HUB_REPO = "Dnl24x/Desktop-Test-Hub"
HUB_BRANCH = "main"
HUB_EXCLUDED = {".git", "__pycache__", ".hub-backups", ".sync-backups"}
EXCLUDED = {".git", "node_modules", "target", ".sync-backups"}


android_build_lock = threading.Lock()
android_build_state = {"running": False, "success": None, "message": "No local build started yet.", "log": "", "apk": ""}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, root=None, hub_dir=None, **kwargs):
        self.root = Path(root).resolve()
        self.hub_dir = Path(hub_dir).resolve()
        super().__init__(*args, directory=str(self.root), **kwargs)

    def log_message(self, fmt, *args):
        print("[hub]", fmt % args)

    def send_json(self, status, payload):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def local_project_git_info(self):
        """Return branch and origin only when the selected folder is its Git root."""
        try:
            result = subprocess.run(
                ["git", "-C", str(self.root), "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode != 0 or Path(result.stdout.strip()).resolve() != self.root:
                return "", ""
            branch = subprocess.run(
                ["git", "-C", str(self.root), "branch", "--show-current"],
                capture_output=True, text=True, timeout=5
            )
            remote = subprocess.run(
                ["git", "-C", str(self.root), "remote", "get-url", "origin"],
                capture_output=True, text=True, timeout=5
            )
            return (
                branch.stdout.strip() if branch.returncode == 0 else "",
                remote.stdout.strip() if remote.returncode == 0 else ""
            )
        except (OSError, subprocess.SubprocessError):
            return "", ""

    def local_sync_target_status(self):
        """The Hub is explicitly configured to sync only Dnl24x/Desktop.

        The selected folder is the local Desktop working copy/preview target.
        Do not second-guess its Git remote or current branch: cloned folders,
        worktrees, detached checkouts, and renamed folders are all valid targets.
        The GitHub source remains fixed by GITHUB_REPO above.
        """
        has_desktop = (self.root / "index.html").is_file()
        return {
            "local_branch": "local Desktop folder",
            "local_repository": GITHUB_REPO,
            "apply_allowed": has_desktop,
            "apply_reason": "" if has_desktop else "The selected folder does not contain the Desktop index.html."
        }

    def find_adb(self):
        candidates = []
        on_path = shutil.which("adb") or shutil.which("adb.exe")
        if on_path:
            candidates.append(Path(on_path))
        for env_name in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
            value = os.environ.get(env_name)
            if value:
                candidates.append(Path(value) / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb"))
        local = self.hub_dir / ".android-platform-tools" / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
        candidates.append(local)
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return None

    def android_device_status(self):
        adb = self.find_adb()
        if not adb:
            return {"ok": True, "adb_ready": False, "devices": [], "message": "Android USB tools are not installed yet. Set them up once from this panel."}
        result = subprocess.run([str(adb), "devices", "-l"], capture_output=True, text=True, timeout=12)
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "ADB could not list devices.").strip())
        devices = []
        for line in result.stdout.splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) >= 2:
                devices.append({"serial": parts[0], "state": parts[1], "details": " ".join(parts[2:])})
        ready = [device for device in devices if device["state"] == "device"]
        message = (f"{len(ready)} Android device connected." if ready else
                   "Phone detected, but USB debugging still needs approval." if any(d["state"] == "unauthorized" for d in devices) else
                   "No Android phone detected. Connect it with a data-capable USB cable.")
        return {"ok": True, "adb_ready": True, "devices": devices, "message": message}

    def install_android_platform_tools(self):
        if os.name != "nt":
            raise RuntimeError("Automatic Platform Tools setup currently supports Windows only.")
        target_root = self.hub_dir / ".android-platform-tools"
        target_root.mkdir(parents=True, exist_ok=True)
        archive_data = github_download(
            "https://dl.google.com/android/repository/platform-tools-latest-windows.zip",
            timeout=120,
            headers={"User-Agent": "Website-Test-Hub/1.0"}
        )
        with zipfile.ZipFile(io.BytesIO(archive_data)) as archive:
            for info in archive.infolist():
                member = PurePosixPath(info.filename)
                if member.is_absolute() or ".." in member.parts:
                    continue
                destination = (target_root / Path(*member.parts)).resolve()
                if os.path.commonpath((str(target_root.resolve()), str(destination))) != str(target_root.resolve()):
                    continue
                if info.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source, destination.open("wb") as output:
                        shutil.copyfileobj(source, output)
        if not self.find_adb():
            raise RuntimeError("Platform Tools downloaded, but adb.exe was not found in the extracted folder.")
        return self.android_device_status()

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/launcher-preview", "/launcher-preview.html"):
            preview_page = self.hub_dir / "launcher-preview.html"
            if not preview_page.is_file():
                self.send_error(404, "Launcher preview is missing from Website Test Hub")
                return
            data = preview_page.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path in ("/", "/**"):
            page = self.hub_dir / "hub.html"
            if not page.is_file():
                self.send_error(404, "hub.html is missing from the Website Test Hub folder")
                return
            data = page.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/hub-update-check":
            try:
                latest = self.get_hub_latest()
                marker = self.hub_dir / ".hub-version"
                installed = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
                self.send_json(200, {
                    "installed": installed[:7] if installed else "Untracked",
                    "latest": latest[:7],
                    "available": installed != latest
                })
            except Exception as error:
                self.send_json(502, {"error": str(error)})
            return

        if path == "/api/branches":
            try:
                self.send_json(200, {"ok": True, "repository": GITHUB_REPO, "branches": self.list_source_branches()})
            except Exception as error:
                self.send_json(502, {"ok": False, "error": str(error)})
            return

        if path == "/api/sync-preview":
            try:
                query = parse_qs(urlparse(self.path).query)
                source_branch = self.validate_source_branch(query.get("branch", [GITHUB_BRANCH])[0])
                preview = self.preview_sync_from_github(source_branch)
                self.send_json(200, {"ok": True, **preview})
            except Exception as error:
                self.send_json(502, {"ok": False, "error": str(error)})
            return

        if path == "/api/backups":
            try:
                self.send_json(200, {"ok": True, "backups": self.list_sync_backups()})
            except Exception as error:
                self.send_json(500, {"ok": False, "error": str(error)})
            return

        if path == "/api/android-device":
            try:
                self.send_json(200, self.android_device_status())
            except Exception as error:
                self.send_json(500, {"ok": False, "error": str(error)})
            return

        if path == "/api/android-screen":
            try:
                adb = self.find_adb()
                if not adb:
                    raise RuntimeError("ADB is not installed.")
                devices = [d for d in self.android_device_status()["devices"] if d["state"] == "device"]
                if not devices:
                    raise RuntimeError("No authorised Android device is connected.")
                query = parse_qs(urlparse(self.path).query)
                serial = query.get("serial", [devices[0]["serial"]])[0]
                if serial not in [d["serial"] for d in devices]:
                    raise RuntimeError("The selected device is not currently connected.")
                shot = subprocess.run([str(adb), "-s", serial, "exec-out", "screencap", "-p"],
                    capture_output=True, timeout=8)
                if shot.returncode != 0 or not shot.stdout.startswith(b"\x89PNG"):
                    raise RuntimeError((shot.stderr.decode("utf-8", "replace") or "Could not capture phone screen.").strip())
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Content-Length", str(len(shot.stdout)))
                self.end_headers()
                self.wfile.write(shot.stdout)
            except Exception as error:
                self.send_json(503, {"ok": False, "error": str(error)})
            return

        if path == "/api/android-project":
            self.send_json(200, self.android_project_status())
            return

        if path == "/api/android-build-status":
            self.send_json(200, android_build_state)
            return

        if path == "/api/status":
            target_status = self.local_sync_target_status()
            self.send_json(200, {
                "project": self.root.name,
                "path": str(self.root),
                "repository": GITHUB_REPO,
                "branch": GITHUB_BRANCH,
                **target_status
            })
            return

        if path == "/api/skin-release-status":
            try:
                config_path = self.root / "src-tauri" / "tauri.conf.json"
                package_path = self.root / "package.json"
                cargo_path = self.root / "src-tauri" / "Cargo.toml"
                main_path = self.root / "src-tauri" / "src" / "main.rs"
                workflow_path = self.root / ".github" / "workflows" / "release.yml"

                config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
                package = json.loads(package_path.read_text(encoding="utf-8")) if package_path.is_file() else {}
                cargo = cargo_path.read_text(encoding="utf-8") if cargo_path.is_file() else ""
                rust_main = main_path.read_text(encoding="utf-8") if main_path.is_file() else ""

                bundle = config.get("bundle", {})
                updater = config.get("plugins", {}).get("updater", {})
                package_dependencies = {
                    **package.get("dependencies", {}),
                    **package.get("devDependencies", {})
                }
                version = str(config.get("version", ""))
                checks = [
                    {"id": "version", "label": "Version is set", "ok": bool(re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", version)), "detail": version or "No Tauri app version found."},
                    {"id": "artifacts", "label": "Signed updater artifacts enabled", "ok": bundle.get("createUpdaterArtifacts") is True, "detail": "Tauri must generate signed updater bundles."},
                    {"id": "public-key", "label": "Updater public key configured", "ok": bool(updater.get("pubkey")) and "CONTENT FROM" not in str(updater.get("pubkey", "")), "detail": "The public key belongs in tauri.conf.json; the private key must never be placed here."},
                    {"id": "endpoint", "label": "Update endpoint configured", "ok": bool(updater.get("endpoints")), "detail": "Installed Wippix copies need a stable HTTPS update manifest URL."},
                    {"id": "rust-plugin", "label": "Native updater plugin registered", "ok": "tauri-plugin-updater" in cargo and "tauri_plugin_updater" in rust_main, "detail": "The Rust updater plugin is not fully wired in yet."},
                    {"id": "js-plugin", "label": "Frontend updater package installed", "ok": "@tauri-apps/plugin-updater" in package_dependencies, "detail": "The desktop UI needs the updater JavaScript API."},
                    {"id": "release-workflow", "label": "Release build workflow exists", "ok": workflow_path.is_file(), "detail": "A release workflow must build, sign and attach the Windows update artifacts."}
                ]
                self.send_json(200, {
                    "ok": True,
                    "version": version or "Not configured",
                    "ready": all(item["ok"] for item in checks),
                    "checks": checks,
                    "signing_secret": "manual",
                    "note": "GitHub Actions secret availability cannot be verified from the local Test Hub. Keep the Tauri signing private key in GitHub Actions secrets only."
                })
            except Exception as error:
                self.send_json(500, {"ok": False, "error": str(error)})
            return

        if path == "/api/export":
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                for file in self.root.rglob("*"):
                    if file.is_file() and not any(part in EXCLUDED for part in file.parts):
                        archive.write(file, file.relative_to(self.root))
            data = buffer.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="Desktop-current.zip"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        super().do_GET()


    def github_latest_commit(self, repository, branch):
        """Read the latest commit from GitHub's Atom feed (no REST API quota)."""
        branch_path = quote(branch, safe="/")
        url = f"https://github.com/{repository}/commits/{branch_path}.atom"
        feed = github_download(url, timeout=25, headers={
            "User-Agent": "Website-Test-Hub/1.6",
            "Accept": "application/atom+xml, application/xml, text/xml"
        }).decode("utf-8", errors="replace")
        match = re.search(r"([0-9a-f]{40})", feed, re.IGNORECASE)
        if not match:
            raise RuntimeError(f"GitHub did not provide a commit ID for {repository} ({branch}).")
        return match.group(1).lower()

    def get_hub_latest(self):
        return self.github_latest_commit(HUB_REPO, HUB_BRANCH)


    def android_project_status(self):
        """Use a saved project when valid; otherwise use the Hub-managed checkout."""
        config = self.hub_dir / ".android-project.json"
        project = None
        source = ""
        if config.is_file():
            try:
                candidate = Path(json.loads(config.read_text(encoding="utf-8")).get("path", "")).resolve()
                if (candidate / "settings.gradle.kts").is_file() and (candidate / "app" / "build.gradle.kts").is_file():
                    project, source = candidate, "saved local folder"
            except Exception:
                project = None
        if project is None:
            managed = (self.hub_dir / ".wippix-launcher-source").resolve()
            if (managed / "settings.gradle.kts").is_file() and (managed / "app" / "build.gradle.kts").is_file():
                project, source = managed, "Hub-managed GitHub checkout"
        return {
            "ok": True, "selected": bool(project), "path": str(project) if project else "",
            "source": source,
            "message": ("Using " + source + ": " + str(project)) if project else
                       "No folder needed — Update Oppo Preview will download Wippix Launcher from GitHub automatically."
        }

    def select_android_project(self):
        if os.name != "nt":
            raise RuntimeError("Folder selection currently supports Windows.")
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            selected = filedialog.askdirectory(title="Select your Wippix Launcher source folder", mustexist=True)
            root.destroy()
        except Exception as error:
            raise RuntimeError("Could not open the Windows folder picker: " + str(error))
        if not selected:
            raise RuntimeError("Folder selection cancelled.")
        project = Path(selected).resolve()
        if not (project / "settings.gradle.kts").is_file() or not (project / "app" / "build.gradle.kts").is_file():
            raise RuntimeError("That folder is not the Wippix Launcher Gradle project. Select the folder containing settings.gradle.kts and app\\build.gradle.kts.")
        (self.hub_dir / ".android-project.json").write_text(json.dumps({"path": str(project)}, indent=2), encoding="utf-8")

    def start_android_build(self, update_from_github=False):
        global android_build_state
        with android_build_lock:
            if android_build_state.get("running"):
                return {"ok": True, "message": "An Android update/build is already running."}
            project_info = self.android_project_status()
            if project_info["selected"]:
                project = Path(project_info["path"])
                managed_checkout = project_info.get("source") == "Hub-managed GitHub checkout"
            elif update_from_github:
                project = (self.hub_dir / ".wippix-launcher-source").resolve()
                managed_checkout = True
            else:
                raise RuntimeError("Use Update Oppo Preview to download the Wippix source automatically, or choose a local source folder.")
            android_build_state = {
                "running": True, "success": None,
                "message": "Checking GitHub for a new Wippix commit…" if update_from_github else "Preparing local Android build…",
                "log": "", "apk": ""
            }
            thread = threading.Thread(
                target=self.android_build_worker,
                args=(project, update_from_github, managed_checkout),
                daemon=True
            )
            thread.start()
        return {
            "ok": True,
            "message": "Checking GitHub for a new commit; if one exists, it will be built and installed on your Oppo." if update_from_github
                      else "Local build started on this PC. GitHub Actions is not involved."
        }

    def android_build_worker(self, project, update_from_github=False, managed_checkout=False):
        global android_build_state
        def update(**values):
            global android_build_state
            with android_build_lock:
                android_build_state = {**android_build_state, **values}
        try:
            if update_from_github:
                connected = [d for d in self.android_device_status()["devices"] if d["state"] == "device"]
                if not connected:
                    raise RuntimeError("Your Oppo is not connected and authorised over USB. Connect it before starting Update Oppo Preview.")
                update(message="Checking GitHub for a new Wippix commit…", log="Repository: Dnl24x/Wippix-Launcher · branch: main")
                git = shutil.which("git") or shutil.which("git.exe")
                if not git:
                    raise RuntimeError("Git for Windows was not found. Install Git for Windows, then retry.")
                cloned_now = False
                if managed_checkout:
                    project.parent.mkdir(parents=True, exist_ok=True)
                    if not (project / ".git").is_dir():
                        if project.exists() and any(project.iterdir()):
                            raise RuntimeError("The Hub-managed Wippix folder exists but is not a Git checkout. Rename or remove that folder, then retry.")
                        clone = subprocess.run(
                            [git, "clone", "--depth", "1", "--branch", "main",
                             "https://github.com/Dnl24x/Wippix-Launcher.git", str(project)],
                            capture_output=True, text=True, timeout=300
                        )
                        if clone.returncode != 0:
                            raise RuntimeError("Could not download Wippix Launcher from GitHub: " + (clone.stderr or clone.stdout).strip())
                        cloned_now = True

                def git_run(*args):
                    result = subprocess.run([git, "-C", str(project), *args], capture_output=True, text=True, timeout=180)
                    if result.returncode != 0:
                        detail = (result.stderr or result.stdout or "Git command failed.").strip()
                        raise RuntimeError(detail)
                    return result.stdout.strip()

                if not (project / "settings.gradle.kts").is_file() or not (project / "app" / "build.gradle.kts").is_file():
                    raise RuntimeError("The Wippix source does not contain the expected Android Gradle project.")
                remote = git_run("remote", "get-url", "origin").lower().replace(".git", "").replace(":", "/").rstrip("/")
                if "github.com/dnl24x/wippix-launcher" not in remote:
                    raise RuntimeError("The selected source folder's origin is not Dnl24x/Wippix-Launcher. Nothing was changed.")
                branch = git_run("branch", "--show-current")
                if branch != "main":
                    raise RuntimeError("The Wippix checkout is on branch '" + branch + "'. Switch it to main before updating.")
                if not cloned_now:
                    update(message="Checking GitHub for a newer commit…", log="Fetching origin/main and comparing commit IDs.")
                    git_run("fetch", "--prune", "origin", "main")
                    local_commit = git_run("rev-parse", "HEAD")
                    remote_commit = git_run("rev-parse", "origin/main")
                    if local_commit == remote_commit:
                        update(
                            message="GitHub source is already current. Retrying the build and phone installation…",
                            log="Local and GitHub commit: " + local_commit[:12] +
                                 "\\nThe previous build or installation may have failed. Rebuilding this exact commit."
                        )
                    else:
                        update(message="New GitHub commit found. Preparing the source folder…",
                               log="Local: " + local_commit[:12] + " · GitHub: " + remote_commit[:12] +
                                    "\\nCleaning only untracked Gradle build/cache outputs.")
                    # Always clean generated Gradle output and retry the build, even when
                    # the source commit is unchanged. A failed build or interrupted ADB
                    # install must never be mistaken for a completed update.
                    git_run("clean", "-fd", "--", "app/build", "build", ".gradle", ".kotlin", "local.properties")
                    dirty = git_run("status", "--porcelain", "--untracked-files=all")
                    if dirty:
                        changed_paths = "\\n".join(line[3:] for line in dirty.splitlines())
                        raise RuntimeError("The Wippix checkout contains local source changes, so the update was safely stopped. No source files were overwritten. Changed paths:\\n" + changed_paths)
                    if local_commit != remote_commit:
                        update(message="Updating Wippix source…",
                               log="Pulling GitHub commit " + remote_commit[:12] + ".")
                        git_run("pull", "--ff-only", "origin", "main")
                latest = git_run("rev-parse", "--short", "HEAD")
                update(message="Source updated to " + latest + ". Preparing incremental build…",
                       log="Wippix source is now at commit " + latest + ".")

            update(message="Checking for Java 17 and Android SDK…")
            java_candidates = []
            java_home = os.environ.get("JAVA_HOME", "")
            if java_home:
                java_candidates.append(Path(java_home) / "bin" / ("java.exe" if os.name == "nt" else "java"))
            path_java = shutil.which("java") or shutil.which("java.exe")
            if path_java:
                java_candidates.append(Path(path_java))
            program_files = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
            program_files_x86 = Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"))
            java_candidates += [
                program_files / "Android" / "Android Studio" / "jbr" / "bin" / "java.exe",
                program_files_x86 / "Android" / "Android Studio" / "jbr" / "bin" / "java.exe",
            ]
            for base in (program_files / "Eclipse Adoptium", program_files / "Microsoft", program_files / "Java"):
                if base.is_dir():
                    java_candidates.extend(base.glob("*/bin/java.exe"))
            def java_major(candidate):
                try:
                    check = subprocess.run([str(candidate), "-version"], capture_output=True, text=True, timeout=10)
                    version_text = (check.stderr or "") + (check.stdout or "")
                    match = re.search(r"version ['\"]?(\d+)", version_text, re.IGNORECASE)
                    if not match:
                        match = re.search(r"openjdk (\d+)", version_text, re.IGNORECASE)
                    return int(match.group(1)) if match else 0
                except (OSError, subprocess.SubprocessError, ValueError):
                    return 0
            java = next((str(candidate) for candidate in java_candidates if candidate.is_file() and java_major(candidate) == 17), None)
            if not java and os.name == "nt":
                # Install a private Temurin JDK 17 for the Hub; no system-wide installer or admin rights.
                jdk_root = self.hub_dir / ".android-build-tools" / "jdk-17"
                existing = list(jdk_root.glob("*/bin/java.exe")) if jdk_root.is_dir() else []
                java = next((str(candidate) for candidate in existing if java_major(candidate) == 17), None)
                if not java:
                    update(message="Downloading a private Java 17 runtime (one-time setup)…",
                           log="The system Java is older than 17. Setting up Temurin JDK 17 inside Website Test Hub.")
                    jdk_data = github_download(
                        "https://api.adoptium.net/v3/binary/latest/17/ga/windows/x64/jdk/hotspot/normal/eclipse",
                        timeout=600, headers={"User-Agent": "Website-Test-Hub/1.7"}
                    )
                    jdk_root.mkdir(parents=True, exist_ok=True)
                    with zipfile.ZipFile(io.BytesIO(jdk_data)) as archive:
                        for info in archive.infolist():
                            member = PurePosixPath(info.filename)
                            if member.is_absolute() or ".." in member.parts:
                                continue
                            destination = (jdk_root / Path(*member.parts)).resolve()
                            if os.path.commonpath((str(jdk_root.resolve()), str(destination))) != str(jdk_root.resolve()):
                                continue
                            if info.is_dir():
                                destination.mkdir(parents=True, exist_ok=True)
                            else:
                                destination.parent.mkdir(parents=True, exist_ok=True)
                                with archive.open(info) as source, destination.open("wb") as target:
                                    shutil.copyfileobj(source, target)
                    existing = list(jdk_root.glob("*/bin/java.exe"))
                    java = next((str(candidate) for candidate in existing if java_major(candidate) == 17), None)
            if not java:
                raise RuntimeError("Could not find or install Java 17. Check your internet connection and retry Update Oppo Preview.")
            java_home_for_build = str(Path(java).resolve().parent.parent)
            update(log="Using Java 17 for Gradle: " + java_home_for_build)
            sdk = os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME")
            if not sdk:
                local_app = Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk"
                program_sdk = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Android" / "Sdk"
                sdk = str(next((p for p in (local_app, program_sdk) if (p / "platforms" / "android-35").is_dir()), ""))
            if not sdk or not (Path(sdk) / "platforms" / "android-35").is_dir():
                raise RuntimeError("Android SDK Platform 35 was not found. Open Android Studio → SDK Manager and install Android 15 / API 35.")
            wrapper = project / ("gradlew.bat" if os.name == "nt" else "gradlew")
            gradle = shutil.which("gradle") or shutil.which("gradle.bat")
            if wrapper.is_file():
                gradle_command = [str(wrapper), "--no-daemon", "--console=plain", "assembleDebug"]
            else:
                if not gradle:
                    gradle_root = self.hub_dir / ".android-build-tools"
                    gradle_exe = gradle_root / "gradle-8.11.1" / "bin" / "gradle.bat"
                    if not gradle_exe.is_file():
                        update(message="Downloading Gradle 8.11.1 locally (one-time setup)…")
                        archive_data = github_download("https://services.gradle.org/distributions/gradle-8.11.1-bin.zip", timeout=180,
                            headers={"User-Agent": "Website-Test-Hub/1.0"})
                        gradle_root.mkdir(parents=True, exist_ok=True)
                        with zipfile.ZipFile(io.BytesIO(archive_data)) as archive:
                            for info in archive.infolist():
                                member = PurePosixPath(info.filename)
                                if member.is_absolute() or ".." in member.parts:
                                    continue
                                destination = (gradle_root / Path(*member.parts)).resolve()
                                if os.path.commonpath((str(gradle_root.resolve()), str(destination))) != str(gradle_root.resolve()):
                                    continue
                                if info.is_dir():
                                    destination.mkdir(parents=True, exist_ok=True)
                                else:
                                    destination.parent.mkdir(parents=True, exist_ok=True)
                                    with archive.open(info) as source, destination.open("wb") as target:
                                        shutil.copyfileobj(source, target)
                    gradle = str(gradle_exe)
                gradle_command = [gradle, "--no-daemon", "--console=plain", "assembleDebug"]
            env = os.environ.copy()
            env["JAVA_HOME"] = java_home_for_build
            env["PATH"] = str(Path(java).resolve().parent) + os.pathsep + env.get("PATH", "")
            env["ANDROID_HOME"] = sdk
            env["ANDROID_SDK_ROOT"] = sdk
            update(message="Building Wippix Launcher locally…", log="Gradle assembleDebug started.")
            command = (["cmd.exe", "/c", *gradle_command] if os.name == "nt" and str(gradle_command[0]).lower().endswith((".bat", ".cmd")) else gradle_command)
            result = subprocess.run(command, cwd=str(project), env=env, capture_output=True, text=True, timeout=1800)
            output = (result.stdout or "") + "\\n" + (result.stderr or "")
            update(log=output[-12000:])
            if result.returncode != 0:
                raise RuntimeError("Gradle build failed. See the build log below.")
            apk = project / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk"
            if not apk.is_file():
                raise RuntimeError("Gradle reported success but the debug APK was not found.")
            devices = [d for d in self.android_device_status()["devices"] if d["state"] == "device"]
            if devices:
                adb = self.find_adb()
                serial = devices[0]["serial"]
                update(message="Build complete. Installing APK on " + serial + "…", apk=str(apk))
                installed = subprocess.run([str(adb), "-s", serial, "install", "-r", str(apk)], capture_output=True, text=True, timeout=120)
                if installed.returncode != 0:
                    raise RuntimeError("APK built, but installation failed: " + (installed.stderr or installed.stdout).strip())
                gradle_file = (project / "app" / "build.gradle.kts").read_text(encoding="utf-8")
                app_id_match = re.search(r'applicationId\s*=\s*["\']([^"\']+)["\']', gradle_file)
                package_id = app_id_match.group(1) if app_id_match else ""
                if package_id:
                    subprocess.run([str(adb), "-s", serial, "shell", "am", "force-stop", package_id], capture_output=True, text=True, timeout=20)
                    launched = subprocess.run([str(adb), "-s", serial, "shell", "monkey", "-p", package_id, "1"], capture_output=True, text=True, timeout=20)
                    if launched.returncode != 0:
                        raise RuntimeError("APK installed, but launcher could not be restarted: " + (launched.stderr or launched.stdout).strip())
                update(running=False, success=True, message=("GitHub update " + latest + " built, installed and restarted on your Oppo." if update_from_github else "Local build installed and launched on your phone. No GitHub APK build was needed."), apk=str(apk), log=(output + "\\n" + installed.stdout)[-12000:])
            else:
                update(running=False, success=True, message="Local APK built successfully. Connect/authorise your phone, then build again to install.", apk=str(apk))
        except Exception as error:
            update(running=False, success=False, message=str(error))

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/api/sync", "/api/hub-update", "/api/backup-restore", "/api/android-tools", "/api/android-project-select", "/api/android-build", "/api/android-update"):
            self.send_error(404)
            return

        origin = self.headers.get("Origin", "")
        if urlparse(origin).hostname not in ("127.0.0.1", "localhost"):
            self.send_json(403, {"ok": False, "error": "This action must be started from the local Website Test Hub page."})
            return

        try:
            if path == "/api/android-tools":
                status = self.install_android_platform_tools()
                self.send_json(200, status)
                return
            if path == "/api/android-project-select":
                self.select_android_project()
                self.send_json(200, {"ok": True, **self.android_project_status()})
                return
            if path == "/api/android-build":
                result = self.start_android_build()
                self.send_json(200, result)
                return
            if path == "/api/android-update":
                result = self.start_android_build(update_from_github=True)
                self.send_json(200, result)
                return
            if path == "/api/backup-restore":
                length = int(self.headers.get("Content-Length", "0") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                result = self.restore_sync_backup(payload.get("backup_id", ""))
                self.send_json(200, {"ok": True, **result})
                return
            if path == "/api/sync":
                length = int(self.headers.get("Content-Length", "0") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                expected_commit = payload.get("expected_commit")
                source_branch = self.validate_source_branch(payload.get("source_branch", GITHUB_BRANCH))
                if not expected_commit:
                    raise RuntimeError("Run a sync preview before applying changes.")
                result = self.sync_from_github(expected_commit, source_branch)
                self.send_json(200, {
                    "ok": True,
                    "updated": result["updated"],
                    "removed": result["removed"],
                    "unchanged": result["unchanged"],
                    "commit": result["commit"][:7],
                    "message": (
                        f"Synced {result['updated']} changed files from {GITHUB_REPO} "
                        f"({result['branch']} · {result['commit'][:7]}). "
                        f"Removed {result['removed']} obsolete synced files; "
                        f"{result['unchanged']} files were already current."
                    )
                })
            else:
                latest = self.get_hub_latest()
                marker = self.hub_dir / ".hub-version"
                installed = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
                if installed == latest:
                    self.send_json(200, {"ok": True, "updated": False, "version": latest[:7], "message": "Website Test Hub is already up to date."})
                    return
                count = self.install_hub_update(latest)
                self.send_json(200, {
                    "ok": True,
                    "updated": True,
                    "version": latest[:7],
                    "files": count,
                    "message": f"Updated Website Test Hub to {latest[:7]}. Restarting automatically…"
                })
                # Restart after the response has been sent so the updated server.py is loaded.
                self.server.restart_requested = True
                # Give the HTTP handler time to flush the successful update response
                # before stopping the listening server and launching the new process.
                threading.Timer(1.5, self.server.shutdown).start()
        except Exception as error:
            self.send_json(500, {"ok": False, "error": str(error)})

    def install_hub_update(self, latest):
        url = f"https://github.com/{HUB_REPO}/archive/refs/heads/{HUB_BRANCH}.zip"
        archive_data = github_download(url, timeout=90, headers={"User-Agent": "Website-Test-Hub/1.4"})

        backup_root = self.hub_dir / ".hub-backups" / time.strftime("%Y%m%d-%H%M%S")
        installed = 0
        with tempfile.TemporaryDirectory(prefix="website_test_hub-hub-update-") as temporary:
            extracted = Path(temporary).resolve()
            with zipfile.ZipFile(io.BytesIO(archive_data)) as archive:
                for info in archive.infolist():
                    member = PurePosixPath(info.filename)
                    if len(member.parts) < 2 or member.is_absolute() or ".." in member.parts:
                        continue
                    if any(part in HUB_EXCLUDED for part in member.parts):
                        continue
                    if info.is_dir() or stat.S_ISLNK(info.external_attr >> 16):
                        continue
                    relative = Path(*member.parts[1:])
                    destination = (extracted / relative).resolve()
                    if os.path.commonpath((str(extracted), str(destination))) != str(extracted):
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source, destination.open("wb") as target:
                        shutil.copyfileobj(source, target)

            if not (extracted / "server.py").is_file() or not (extracted / "hub.html").is_file():
                raise RuntimeError("The latest GitHub archive is missing required Website Test Hub files.")

            for source in extracted.rglob("*"):
                if not source.is_file():
                    continue
                relative = source.relative_to(extracted)
                target = self.hub_dir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    backup = backup_root / relative
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, backup)
                shutil.copy2(source, target)
                installed += 1

        (self.hub_dir / ".hub-version").write_text(latest, encoding="utf-8")
        return installed

    def list_sync_backups(self):
        """Return dated backup folders created by project sync and restore operations."""
        backup_root = self.hub_dir / ".sync-backups"
        if not backup_root.is_dir():
            return []
        backups = []
        for folder in backup_root.iterdir():
            if not folder.is_dir() or folder.is_symlink():
                continue
            files = [item for item in folder.rglob("*") if item.is_file() and not item.is_symlink()]
            if not files:
                continue
            name = folder.name
            try:
                parsed = time.strptime(name[:15], "%Y%m%d-%H%M%S")
                label = time.strftime("%d %b %Y, %H:%M:%S", parsed)
            except ValueError:
                label = name
            kind = "Restore safety copy" if name.startswith("restore-") else "Sync backup"
            backups.append({"id": name, "label": label, "kind": kind, "files": len(files), "sort": folder.stat().st_mtime})
        backups.sort(key=lambda item: item["sort"], reverse=True)
        for item in backups:
            item.pop("sort", None)
        return backups

    def restore_sync_backup(self, backup_id):
        """Restore a selected backup, preserving current matching files first."""
        if not isinstance(backup_id, str) or not backup_id or Path(backup_id).name != backup_id or backup_id in (".", ".."):
            raise RuntimeError("Invalid backup selection.")
        backup_root = (self.hub_dir / ".sync-backups").resolve()
        source_root = (backup_root / backup_id).resolve()
        if os.path.commonpath((str(backup_root), str(source_root))) != str(backup_root):
            raise RuntimeError("The selected backup is outside the backup folder.")
        if not source_root.is_dir() or source_root.is_symlink():
            raise RuntimeError("That backup no longer exists.")
        files = [item for item in source_root.rglob("*") if item.is_file() and not item.is_symlink()]
        if not files:
            raise RuntimeError("That backup contains no restorable files.")
        safety_name = "restore-" + time.strftime("%Y%m%d-%H%M%S")
        safety_root = backup_root / safety_name
        if safety_root.exists():
            safety_name += "-" + str(int(time.time() * 1000))
            safety_root = backup_root / safety_name
        restored = 0
        for source in files:
            relative = source.relative_to(source_root)
            target = (self.root / relative).resolve()
            if os.path.commonpath((str(self.root), str(target))) != str(self.root):
                raise RuntimeError("Backup contains an unsafe file path.")
            if target.exists():
                if not target.is_file():
                    raise RuntimeError(f"Cannot restore over a directory: {relative.as_posix()}")
                safety_target = safety_root / relative
                safety_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, safety_target)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            restored += 1
        return {
            "restored": restored,
            "message": f"Restored {restored} file{'s' if restored != 1 else ''}. Current matching files were saved in a new restore safety backup."
        }

    def validate_source_branch(self, branch):
        if not isinstance(branch, str) or not branch or len(branch) > 240:
            raise RuntimeError("Choose a valid GitHub source branch.")
        if branch.startswith("/") or branch.endswith("/") or branch.endswith(".") or "//" in branch or ".." in branch or "@{" in branch:
            raise RuntimeError("That branch name is not valid.")
        if any(ord(char) < 33 or char in ("~", "^", ":", "?", "*", "[", "\\") for char in branch):
            raise RuntimeError("That branch name contains unsupported characters.")
        if any(part.startswith(".") or part.endswith(".lock") for part in branch.split("/")):
            raise RuntimeError("That branch name is not valid.")
        return branch

    def list_source_branches(self):
        # This Hub is intentionally configured to preview/sync main only.
        # Avoid GitHub's unauthenticated REST API, which is rate-limited by IP.
        return [GITHUB_BRANCH]

    def get_project_latest(self, branch=GITHUB_BRANCH):
        branch = self.validate_source_branch(branch)
        return self.github_latest_commit(GITHUB_REPO, branch)

    def preview_sync_from_github(self, source_branch=GITHUB_BRANCH):
        """Compare a selected GitHub branch with the local project without changing files."""
        source_branch = self.validate_source_branch(source_branch)
        commit = self.get_project_latest(source_branch)
        url = f"https://github.com/{GITHUB_REPO}/archive/{commit}.zip"
        archive_data = github_download(url, timeout=90, headers={
            "User-Agent": "Website-Test-Hub/1.4",
            "Accept": "application/zip, application/octet-stream"
        })
        manifest_path = self.hub_dir / ".sync-manifest.json"
        try:
            previous = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
        except (OSError, json.JSONDecodeError):
            previous = {}
        previous_files = set(previous.get("files", []))
        added, changed, unchanged = [], [], []
        new_files = set()
        with tempfile.TemporaryDirectory(prefix="website_test_hub-preview-") as temporary:
            extracted = Path(temporary).resolve()
            with zipfile.ZipFile(io.BytesIO(archive_data)) as archive:
                for info in archive.infolist():
                    member = PurePosixPath(info.filename)
                    if len(member.parts) < 2 or member.is_absolute() or ".." in member.parts:
                        continue
                    if any(part in EXCLUDED for part in member.parts) or info.is_dir() or stat.S_ISLNK(info.external_attr >> 16):
                        continue
                    relative_posix = PurePosixPath(*member.parts[1:])
                    relative = Path(*relative_posix.parts)
                    destination = (extracted / relative).resolve()
                    if os.path.commonpath((str(extracted), str(destination))) != str(extracted):
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source, destination.open("wb") as target:
                        shutil.copyfileobj(source, target)
                    name = relative_posix.as_posix()
                    new_files.add(name)
                    local = self.root / relative
                    if not local.exists():
                        added.append(name)
                    elif local.is_file() and local.read_bytes() == destination.read_bytes():
                        unchanged.append(name)
                    else:
                        changed.append(name)
            if not (extracted / "index.html").is_file():
                raise RuntimeError("GitHub archive did not contain index.html at its root.")
        target_status = self.local_sync_target_status()
        return {
            "commit": commit,
            "source_branch": source_branch,
            **target_status,
            "added": sorted(added),
            "changed": sorted(changed),
            "removed": sorted(previous_files - new_files),
            "unchanged": len(unchanged)
        }

    def sync_from_github(self, expected_commit=None, source_branch=GITHUB_BRANCH):
        target_status = self.local_sync_target_status()
        if not target_status["apply_allowed"]:
            raise RuntimeError("Cannot apply public GitHub sync: " + target_status["apply_reason"] + " Choose the correct Desktop main checkout.")
        # Apply only the exact commit and source branch reviewed in the preview.
        source_branch = self.validate_source_branch(source_branch)
        commit = expected_commit or self.get_project_latest(source_branch)
        if self.get_project_latest(source_branch) != commit:
            raise RuntimeError("GitHub changed after the preview. Please preview the sync again.")
        url = f"https://github.com/{GITHUB_REPO}/archive/{commit}.zip"
        archive_data = github_download(url, timeout=90, headers={
            "User-Agent": "Website-Test-Hub/1.4",
            "Accept": "application/zip, application/octet-stream"
        })

        manifest_path = self.hub_dir / ".sync-manifest.json"
        try:
            previous = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
        except (OSError, json.JSONDecodeError):
            previous = {}
        previous_files = set(previous.get("files", []))

        updated = 0
        unchanged = 0
        removed = 0
        new_files = set()
        backup_root = self.hub_dir / ".sync-backups" / time.strftime("%Y%m%d-%H%M%S")

        with tempfile.TemporaryDirectory(prefix="website_test_hub-sync-") as temporary:
            extracted = Path(temporary).resolve()
            with zipfile.ZipFile(io.BytesIO(archive_data)) as archive:
                for info in archive.infolist():
                    member = PurePosixPath(info.filename)
                    if len(member.parts) < 2 or member.is_absolute() or ".." in member.parts:
                        continue
                    if any(part in EXCLUDED for part in member.parts):
                        continue
                    if info.is_dir() or stat.S_ISLNK(info.external_attr >> 16):
                        continue

                    relative_posix = PurePosixPath(*member.parts[1:])
                    relative = Path(*relative_posix.parts)
                    destination = (extracted / relative).resolve()
                    if os.path.commonpath((str(extracted), str(destination))) != str(extracted):
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source, destination.open("wb") as target:
                        shutil.copyfileobj(source, target)
                    new_files.add(relative_posix.as_posix())

            if not (extracted / "index.html").is_file():
                raise RuntimeError("GitHub archive did not contain index.html at its root. No local files were changed.")

            # Install only changed files, preserving a backup of every overwritten file.
            for source in extracted.rglob("*"):
                if not source.is_file():
                    continue
                relative = source.relative_to(extracted)
                relative_name = relative.as_posix()
                target = self.root / relative
                target.parent.mkdir(parents=True, exist_ok=True)

                if target.is_file() and target.read_bytes() == source.read_bytes():
                    unchanged += 1
                    continue

                if target.exists():
                    backup = backup_root / relative
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    if target.is_file():
                        shutil.copy2(target, backup)
                    else:
                        raise RuntimeError(f"Cannot replace a directory with a repository file: {relative_name}")

                shutil.copy2(source, target)
                updated += 1

            # Remove only files that the previous Website Test Hub sync explicitly managed.
            # Untracked/local-only files in the user's project folder are never deleted.
            for old_name in sorted(previous_files - new_files):
                old_relative = PurePosixPath(old_name)
                if old_relative.is_absolute() or ".." in old_relative.parts or any(part in EXCLUDED for part in old_relative.parts):
                    continue
                target = (self.root / Path(*old_relative.parts)).resolve()
                if os.path.commonpath((str(self.root), str(target))) != str(self.root):
                    continue
                if target.is_file():
                    backup = backup_root / Path(*old_relative.parts)
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, backup)
                    target.unlink()
                    removed += 1

        manifest_path.write_text(json.dumps({
            "repository": GITHUB_REPO,
            "branch": source_branch,
            "commit": commit,
            "files": sorted(new_files)
        }, indent=2), encoding="utf-8")

        return {
            "updated": updated,
            "removed": removed,
            "unchanged": unchanged,
            "commit": commit,
            "branch": source_branch
        }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("project", help="Path to your Desktop project folder")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    root = Path(args.project).expanduser().resolve()
    if not (root / "index.html").is_file():
        raise SystemExit(f"Could not find index.html in: {root}")

    hub_dir = Path(__file__).resolve().parent

    def make_handler(*args, **kwargs):
        return Handler(*args, root=root, hub_dir=hub_dir, **kwargs)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler)
    server.restart_requested = False
    print("\nWebsite Test Hub is running.")
    print(f"Project: {root}")
    print(f"Hub:     http://127.0.0.1:{args.port}/")
    print(f"Preview: http://127.0.0.1:{args.port}/index.html")
    print(f"GitHub:  https://github.com/{GITHUB_REPO}/tree/{GITHUB_BRANCH}")
    print("Only this PC can access it. Press Ctrl+C to stop.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nHub stopped.")
    finally:
        server.server_close()

    if server.restart_requested:
        print("Website Test Hub update installed. Restarting automatically…")
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), str(root), "--port", str(args.port)],
            cwd=str(hub_dir)
        )


if __name__ == "__main__":
    main()
