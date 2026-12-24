#!/usr/bin/env bash

# Sourced after release-candidate.sh.
release_version_from_tag() {
	local tag="$1"
	if [[ "$tag" =~ ^v([0-9]+\.[0-9]+\.[0-9]+)(-rc\.[1-9][0-9]*)?$ ]]; then
		printf '%s\n' "${BASH_REMATCH[1]}${BASH_REMATCH[2]}"
	else
		echo "Use a release version such as v1.8.0 or v1.8.0-rc.1." >&2
		return 1
	fi
}

is_release_candidate_tag() {
	[[ "$1" == *-rc.* ]]
}

release_is_prerelease() {
	if is_release_candidate_tag "$1"; then
		echo true
	else
		echo false
	fi
}

previous_stable_tag() {
	local sha="$1" published_tags ancestors tag
	published_tags="$(gh api --paginate "repos/$GITHUB_REPOSITORY/releases?per_page=100" \
		--jq '.[] | select(.draft == false and .prerelease == false) | .tag_name')" || return
	ancestors="$(git tag --merged "$sha" --sort=-version:refname)" || return
	while IFS= read -r tag; do
		if [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] && grep -Fxq -- "$tag" <<<"$published_tags"; then
			printf '%s\n' "$tag"
			return
		fi
	done <<<"$ancestors"
}

write_release_notes() {
	local tag="$1" sha="$2" previous generated
	local -a fields=(-f "tag_name=$tag" -f "target_commitish=$sha")
	previous="$(previous_stable_tag "$sha")" || return
	if [[ -n "$previous" ]]; then
		fields+=(-f "previous_tag_name=$previous")
	fi
	generated="$(gh api --method POST "repos/$GITHUB_REPOSITORY/releases/generate-notes" \
		"${fields[@]}" --jq .body)" || return
	cat <<'EOF'
## Highlights

<!-- Summarize the release in a few sentences. -->

## Upgrade notes

<!-- Add compatibility requirements, migration steps, or the order to upgrade companion components. -->

## New features and improvements

<!-- Describe what users can now do or what has improved. -->

## Fixes

<!-- Describe the problems users will see resolved. -->

## Known issues

<!-- Include any limitations or workarounds that affect this release. -->

[Downloads and release history](https://zenstream.dev/download/installer/) · [Documentation](https://zenstream.dev/docs/)

## Full changelog

<details>
<summary>Pull requests and contributors</summary>

EOF
	printf '%s\n\n</details>\n' "$generated"
}

# For drafts without a Git tag, the target commit is the source of truth.
# Once a tag exists, verify its peeled commit instead.
check_release_target() {
	local tag="$1" sha="$2" target="$3" tag_sha
	tag_sha="$(remote_tag_commit_sha "refs/tags/$tag")" || return
	if [[ "${tag_sha:-$target}" != "$sha" ]]; then
		echo "Release $tag does not point to the verified candidate $sha." >&2
		return 1
	fi
}

release_draft_state() {
	local tag="$1" sha="$2" state target prerelease draft
	state="$(gh release view "$tag" --json targetCommitish,isPrerelease,isDraft \
		--jq '[.targetCommitish, .isPrerelease, .isDraft] | @tsv')" || return
	IFS=$'\t' read -r target prerelease draft <<<"$state"
	check_release_target "$tag" "$sha" "$target" || return
	if [[ "$prerelease" != "$(release_is_prerelease "$tag")" || ( "$draft" != true && "$draft" != false ) ]]; then
		echo "Release $tag has unexpected GitHub draft or prerelease settings." >&2
		return 1
	fi
	printf '%s\n' "$draft"
}

create_release_draft() {
	local tag="$1" sha="$2" state notes
	local -a args=(--draft --title "$tag" --target "$sha")
	if ! gh release view "$tag" --json tagName >/dev/null 2>&1; then
		check_release_target "$tag" "$sha" "$sha" || return
		notes="$RUNNER_TEMP/release-notes.md"
		write_release_notes "$tag" "$sha" > "$notes" || return
		if is_release_candidate_tag "$tag"; then
			args+=(--prerelease)
		fi
		gh release create "$tag" "${args[@]}" --notes-file "$notes" || return
	fi
	state="$(release_draft_state "$tag" "$sha")" || return
	if [[ "$state" != true ]]; then
		echo "Release $tag is already public. Use publish-draft to retry finalization." >&2
		return 1
	fi
}

write_release_verification() {
	local sha="$1" asset checksum
	shift
	printf '%s\n' "$sha"
	(
		set -o pipefail
		for asset in "$@"; do
			# Hash the original bytes and write the same marker on both runners.
			checksum="$(sha256sum --binary < "$asset")" || exit 1
			printf '%s  %s\n' "${checksum%% *}" "${asset##*/}"
		done | LC_ALL=C sort
	)
}

seal_release_draft() {
	local tag="$1" sha="$2" verification url
	shift 2
	verification="$RUNNER_TEMP/release-verification.txt"
	write_release_verification "$sha" "$@" > "$verification" || return
	gh release upload "$tag" "$verification" --clobber || return
	url="$(gh release view "$tag" --json url --jq .url)" || return
	printf '### Release draft ready for review\n\n[Open %s on GitHub](%s), edit and save the draft, then run **Version and Release** with **publish-draft** and this tag.\n' \
		"$tag" "$url" >> "$GITHUB_STEP_SUMMARY"
}

verify_release_draft_assets() {
	local tag="$1" sha="$2" directory="$3" expected_count="$4"
	shift 4
	local manifest="$directory/release-verification.txt" asset
	local -a patterns=(--pattern release-verification.txt) assets=()
	for asset in "$@"; do
		patterns+=(--pattern "$asset")
	done
	gh release download "$tag" --dir "$directory" "${patterns[@]}" || return
	for asset in "$directory"/*; do
		[[ "$asset" != "$manifest" ]] || continue
		[[ -f "$asset" && -s "$asset" ]] || return 1
		assets+=("$asset")
	done
	if (( ${#assets[@]} != expected_count )); then
		echo "Draft $tag has an unexpected number of release assets." >&2
		return 1
	fi
	write_release_verification "$sha" "${assets[@]}" > "$directory/expected-verification.txt" || return
	# Older Windows drafts used the binary marker for the same raw bytes.
	if ! (
		set -o pipefail
		LC_ALL=C sed -E 's/^([0-9a-f]{64}) \*/\1  /' "$manifest" |
			cmp - "$directory/expected-verification.txt"
	); then
		echo "Draft $tag no longer matches the verified candidate and assets. Prepare the draft again." >&2
		return 1
	fi
}

publish_release_draft() {
	local tag="$1" sha="$2" state tag_sha tag_ref="refs/tags/$1"
	state="$(release_draft_state "$tag" "$sha")" || return
	if [[ "$state" == true ]]; then
		tag_sha="$(remote_tag_commit_sha "$tag_ref")" || return
		if [[ -z "$tag_sha" ]]; then
			git push origin "$sha:$tag_ref" || return
		fi
		check_release_target "$tag" "$sha" "" || return
		if is_release_candidate_tag "$tag"; then
			gh release edit "$tag" --draft=false --prerelease --latest=false || return
		else
			gh release edit "$tag" --draft=false --latest || return
		fi
	fi
	[[ "$(release_draft_state "$tag" "$sha")" == false ]] &&
		check_release_target "$tag" "$sha" ""
}
