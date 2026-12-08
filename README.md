# Website Test Hub

A local preview dashboard and one-way GitHub sync tool for the Wippix Desktop project. It uses Python's standard library.

## Start it on Windows

1. Stop any currently running Website Test Hub window with **Ctrl+C**.
2. Double-click `start-hub.bat`.
3. The launcher checks for a neighboring `Desktop` folder. It only accepts that folder if it is the actual `Dnl24x/Desktop` Git checkout on local branch `main`.
4. If the old folder is a ZIP extraction or the wrong repository, a Windows folder picker opens. Select the actual cloned `Dnl24x/Desktop` repository folder — the folder containing both `index.html` and the hidden `.git` directory.
5. Open http://127.0.0.1:8765/.

**Important:** A folder named `CometOS-Desktop-main` extracted from a ZIP is not a Git checkout. It cannot be used as the safe Apply target. If you do not have the `Dnl24x/Desktop` repository cloned, clone it with GitHub Desktop first, then select that folder.

## Sync from GitHub

The dashboard previews source branches from https://github.com/Dnl24x/Desktop. Choose a branch, then select **Preview GitHub sync** to review changes before applying them.

Apply is enabled only when the selected local folder is the root of the `Dnl24x/Desktop` Git repository on branch `main`. The selected GitHub source branch can be a review branch; the local target remains the main checkout. The server checks this again before writing files.

Files being replaced are backed up in the Website Test Hub folder. Only files explicitly tracked by a previous hub sync are eligible for removal when they disappear from the repository; local-only files are left untouched. Sync is one-way (GitHub to your PC), not a push to GitHub.

## Backups, updates, and export

Use **Backup manager** to restore a previous sync backup. **Website Test Hub updates** checks and installs updates from https://github.com/Dnl24x/Desktop-Test-Hub.

Use **Export current project ZIP** to create a ZIP of the local project being previewed.

## Wippix skin releases

The **Wippix skin release** panel checks whether the local Desktop project has the pieces required for signed in-app updates: a valid app version, Tauri updater artifacts, an embedded public key, a secure update endpoint, the native and JavaScript updater plugins, and a release build workflow.

This is a readiness check only. Previewing or applying a GitHub sync never publishes an update to installed Wippix copies. A release must be deliberately built and published after the updater is configured. The Tauri signing private key must be stored as a protected GitHub Actions secret and must never be committed to the repository or placed in the public app configuration.

## Privacy

The server listens only on `127.0.0.1`, so it is accessible from this PC only. Project files are not uploaded automatically.


## Wippix Launcher preview

The Hub includes a **Preview project** selector for Wippix Desktop and Wippix Launcher. The Launcher view is hosted inside this same local Website Test Hub at `/launcher-preview.html`; it is not a separate Live Lab website. The browser preview now follows the native Wippix Launcher 0.2.0 screen structure: home screen and clock card, app grid and pages, four-slot dock, App Library and categories, Control Centre, Settings, Dock & Apps, and Dynamic Island settings. Grid editing, icon drag-and-drop, app search, dock selection, wallpaper preview, and island sizing/position controls are interactive and update immediately. This is still a browser-side companion, not an Android emulator or a pixel-identical rendering of the Compose app: the browser uses representative app icons and wallpaper, while installed apps, actual Android widgets, live notification data, system settings, and overlay permissions require the Android device. The Desktop branch preview/sync and its backup safeguards remain unchanged.
