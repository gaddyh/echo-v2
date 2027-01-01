# Private GuardMyTeen dependency

Echo's `prod` and `dev` extras install the same immutable Git commit of
`gaddyh/guardmyteen_ai` from `pyproject.toml`. Changing the source
repository's visibility does not require changing either pin or any
analyzer/prompt code.

## Before changing visibility

1. Verify that the GitHub Apps for ChatGPT/Codex and Render have access to
   the repositories and that the GitHub plan supports required checks
   and auto-merge on private repositories. Do not disable branch protection.
2. Create **separate** fine-grained credentials for Actions and Render,
   scoped to `gaddyh/guardmyteen_ai` with Contents: read-only. Use an
   expiration date and record the rotation deadline. Never put credentials
   in URLs, code, logs, or PR comments.
3. Save the CI token as the Actions repository secret
   `GUARDMYTEEN_REPO_TOKEN` in `echo-v2`. The CI install step uses it
   only for the dependency install. Fork pull requests do not receive
   repository secrets under default GitHub security settings; never
   switch to `pull_request_target` to work around this.
4. Set the equivalent Render service secret `GUARDMYTEEN_REPO_TOKEN`
   and Build Command to:

   ```sh
   python scripts/install_dependencies.py prod
   ```

   Save without deploying if the dashboard permits it. Keep automatic
   deployment enabled. Do not change the production build command until
   the installer is merged; use the next approved CI-green deployment.
5. The installer forwards the original pip invocation unchanged when
   the token is absent. If present, a process-local Git credential
   helper answers only for the exact HTTPS GuardMyTeen repository path.
   The token is never inserted into a Git URL, stored by a credential
   helper, or committed. CI and Render build processes must be trusted;
   the pinned package's build hooks run during installation.

## Verification

- Before privatization, test the installer and run the normal CI suite.
  A successful public clone does **not** prove private auth works.
- Make `echo-v2` private first after checking required checks and Render's
  GitHub App access. Confirm the next approved auto-deploy succeeds.
- Make `guardmyteen_ai` private only after both credentials and the
  Render build command are configured. Run a fresh CI build, then an
  approved auto-deploy; verify both installs resolve the exact existing
  commit and the production service is healthy. Do not bypass CI or
  manually redeploy solely as a test.
- If an install fails, diagnose credential access or expiration before
  retrying. Keep the existing live deployment and avoid changing pins.

Local development can keep using an existing Git credential manager or
run `python scripts/install_dependencies.py dev` with a scoped token
loaded securely into its environment. Do not place token values in
shell history. Rotate each credential independently before expiry.
