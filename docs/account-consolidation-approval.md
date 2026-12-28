# Retired account transfer

The root account transfer and consolidation actions have been retired. Existing accounts, roles, passwords, permissions and downloaded media remain unchanged. Administrators can manage accounts through the normal account administration controls.

Administrator sign-in uses the current account username only. Migration 0088 removes historical username mappings. Existing accounts and their current credentials remain intact. An imported administrator whose name collided during the original upgrade received an available -admin suffix. Restore a pre-upgrade database backup if an older installation needs the historical mappings.

Read-only receipt and device recovery endpoints remain available for transfers already committed by earlier versions. New transfer requests are unavailable. Historical database migrations and records are preserved for upgrade compatibility.
