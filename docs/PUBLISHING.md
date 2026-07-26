# Publishing to a public GitHub repository

Do not publish credentials or local runtime state. The destination repository
must be empty, and must not be created with an extra README or licence commit.

## 1. Verify the working tree

```bash
git status --short
node scripts/check-public-release.mjs
npm run check
git diff --check
```

`check-public-release.mjs` scans every tracked file for credentials, private
keys, tokens and machine-specific paths. It only sees the current commit.

## 2. Check what the history exposes

A clean working tree says nothing about old commits. Check all three:

```bash
git remote -v                      # a local filesystem path here leaks your disk layout
git log --format='%an <%ae>' | sort -u   # every author identity you will publish
git rev-list --count HEAD          # how much internal history comes with it
```

Anything you would not put in a public README — a personal email, an internal
branch name, a fork origin — is visible in the history even if the files are
clean. For an inherited history, also run a dedicated scanner such as gitleaks:
deleting a secret in a later commit does not remove it from earlier ones.

## 3. Publish

### Recommended: a clean one-commit snapshot

Use this whenever the history contains anything from step 2 you would rather
not publish. It builds a separate repository and does not touch your working
checkout or its remotes.

```bash
PUBLIC_DIR="$(mktemp -d)"
git archive HEAD | tar -x -C "$PUBLIC_DIR"
git -C "$PUBLIC_DIR" init -b main
git -C "$PUBLIC_DIR" add -A
git -C "$PUBLIC_DIR" commit -m "Cogway 2.0.0"
git -C "$PUBLIC_DIR" remote add origin https://github.com/coldvisixn/cogway.git
git -C "$PUBLIC_DIR" push -u origin main
```

The snapshot contains only the files tracked by the selected commit — no prior
history, no ignored credentials, no local state. Set the commit author
explicitly (`git -C "$PUBLIC_DIR" -c user.name=… -c user.email=… commit`) if the
global Git identity is not the one you want published.

### Alternative: publish the existing history

```bash
git remote add github https://github.com/coldvisixn/cogway.git
git push -u github main
```

Only after step 2 came back clean on the **complete reachable** history.

## 4. Check the repository URL

The tree points at `https://github.com/coldvisixn/cogway`. Publishing anywhere
else — a fork, a mirror, a rename — means updating every occurrence:

```bash
grep -rn "github.com/coldvisixn/cogway" --include=*.md --include=*.json .
```

It appears in `package.json` (`repository`, `bugs`, `homepage`), in the clone
command of both READMEs and both quick starts (`QUICKSTART.md`,
`QUICKSTART.ru.md`), and in this file.

## 5. GitHub settings

- Enable private vulnerability reporting.
- Enable secret scanning and push protection.
- Protect `main` and require the `CI` workflow for pull requests.
- Attach a release ZIP to a tag so people without Git can download the project.
- Never attach runtime logs, account files or `.env` to a release or issue.

## 6. Verify from the outside

Clone the published repository into a fresh directory and run the install once:

```bash
git clone https://github.com/coldvisixn/cogway.git /tmp/cogway-check
cd /tmp/cogway-check && node cli/index.mjs setup --no-start
node cli/index.mjs doctor
```

This is the only reliable way to catch an accidental dependency on a file that
exists only in your own checkout.
