# AGENTS.md

## Commands

- Install: `python -m pip install -r requirements.txt`
- Review a script first: `python scripts/run.py --prompt "TOPIC" --review`
- Build locally without publishing: `python scripts/run.py --from-brief PATH --dry-run`

## Rules

- Default to `--review` and `--dry-run`; publishing to YouTube or Instagram requires explicit approval.
- Keep API keys, OAuth credentials, and platform tokens in ignored local environment files only.
- Never print, copy, or commit credentials. Refer to keys by variable name or fingerprint only.
- Treat Unsplash as an optional photo source; verify that Pexels fallback is not hiding Unsplash authentication failures.
- Preserve generated output and learning logs unless the task explicitly targets them.
- Preserve unrelated working-tree changes.

## Unsplash rotation

- The runtime reads `UNSPLASH_ACCESS_KEY`; the secret key is not required by current Python runtime paths.
- Before deleting an Unsplash application, confirm the retained access-key fingerprint belongs to a different application.
- After revocation, run a direct search check and verify both image and media agent paths without relying on fallback.

## Cross-platform engineering (mandatory)

- Maintain one shared codebase for macOS and native Windows; Linux remains supported where already applicable. Keep workflow, artifact schemas, business logic and public interfaces identical. Isolate necessary OS-specific behavior in `platform_support.py` or thin launchers, not separate project forks.
- Before adding any system dependency or OS-specific API, prove the actual requirement and consider a native equivalent. Do not require WSL, Docker, virtual machines, admin changes or new third-party dependencies without evidence and owner approval for system changes.
- Keep persisted artifact paths portable and validate traversal; use `pathlib`, explicit UTF-8, portable file locking/atomic updates and subprocess argument lists. Use shared media tool resolution and FFmpeg-specific path escaping (not shell quoting).
- For changes involving storage, processes, media or launchers, verify on native target OSes. Test Windows filesystem/process semantics and real rendered output, not just import/build success. Preserve existing Mac behavior, data, API integrations and dry-run safeguards. Record verified outcomes and outstanding limitations in PROJECT_REVIEW.md; do not claim a platform passed from Linux-only tests.
