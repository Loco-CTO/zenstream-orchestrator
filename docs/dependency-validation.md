# Dependency validation

Use the Node version in .node-version and npm 11.8.0 for the dashboard and launcher.
Run npm ci --strict-peer-deps and npm run check:dependencies in each directory.
The Windows build uses pnpm 11.10.0 for the pinned Web client.

The dashboard uses the Next.js flat ESLint configuration. The checked-in
frontend/eslint-suppressions.json records existing React effect diagnostics by
file and count so the newly working lint command can reject additional violations
without changing dashboard behavior. Reduce the baseline as these effects are
reworked and use ESLint's --prune-suppressions to remove obsolete entries.
Dependency peer checks have no suppression or compatibility bypass.
