#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$script_dir/release-draft.sh"
test_root="$(mktemp -d)"
trap 'rm -rf "$test_root"' EXIT
export GITHUB_REPOSITORY=example/project RUNNER_TEMP="$test_root"
export GITHUB_STEP_SUMMARY="$test_root/summary.md"
sha=0123456789012345678901234567890123456789
tag=v1.8.0-rc.2
mkdir "$test_root/uploaded"

gh() {
	printf '%s\n' "$*" >> "$test_root/calls"
	case "$1 $2" in
		'api --paginate')
			printf '%s\n' v2.0.0 v1.7.0 v1.7.0-rc.1 v1.6.0
			;;
		'api --method')
			printf '## What changed\n\n- Example pull request #1\n'
			;;
		'release view')
			[[ -f "$test_root/draft" ]] || return 1
			case "$5" in
				tagName) printf '%s\n' "$tag" ;;
				url) printf 'https://github.com/example/project/releases/tag/%s\n' "$tag" ;;
				*) cat "$test_root/draft" ;;
			esac
			;;
		'release create')
			[[ "$*" == *"--draft"* && "$*" == *"--target $sha"* && "$*" == *"--prerelease"* ]]
			cp -- "${@: -1}" "$test_root/body"
			printf '%s\ttrue\ttrue\n' "$sha" > "$test_root/draft"
			;;
		'release upload')
			cp -- "$4" "$test_root/uploaded/"
			;;
		'release download')
			cp -- "$test_root/uploaded/"* "$5/"
			;;
		'release edit')
			[[ -f "$test_root/tag" ]]
			if [[ "$tag" == *-rc.* ]]; then
				[[ "$*" == *"--prerelease --latest=false"* ]]
			else
				[[ "$*" == *"--latest" && "$*" != *"--prerelease"* ]]
			fi
			printf '%s\t%s\tfalse\n' "$sha" "$(release_is_prerelease "$tag")" > "$test_root/draft"
			;;
		*) echo "Unexpected gh invocation: $*" >&2; return 1 ;;
	esac
}

git() {
	case "$1" in
		tag) printf '%s\n' v1.7.9 v1.7.1-rc.1 v1.7.0 v1.6.0 ;;
		push) printf '%s\n' "${3%%:*}" > "$test_root/tag" ;;
		*) return 1 ;;
	esac
}

remote_tag_commit_sha() {
	if [[ -f "$test_root/tag" ]]; then
		cat "$test_root/tag"
	fi
}

test "$(release_version_from_tag "$tag")" = 1.8.0-rc.2
test "$(release_version_from_tag v1.8.0)" = 1.8.0
if release_version_from_tag v1.8.0-rc.0 || release_version_from_tag v1.8.0-preview; then
	echo "Invalid release tag accepted." >&2
	exit 1
fi

create_release_draft "$tag" "$sha"
grep -Fq "previous_tag_name=v1.7.0" "$test_root/calls"
for heading in 'Highlights' 'Upgrade notes' 'New features and improvements' 'Fixes' 'Known issues' 'Full changelog'; do
	grep -Fxq "## $heading" "$test_root/body"
done
test "$(tail -n 1 "$test_root/body")" = '</details>'
grep -Fq 'Example pull request #1' "$test_root/body"

printf 'Editor wrote this note.\n' > "$test_root/body"
create_release_draft "$tag" "$sha"
grep -Fxq 'Editor wrote this note.' "$test_root/body"
test "$(grep -c 'release create' "$test_root/calls")" = 1
if release_draft_state "$tag" 0000000000000000000000000000000000000000; then
	echo "Release pointing to another candidate was accepted." >&2
	exit 1
fi

printf 'Zen\r\n\000\032\377\n' > "$test_root/release fixture.exe"
printf 'checksums\r\n' > "$test_root/SHA256SUMS.txt"
cp -- "$test_root/release fixture.exe" "$test_root/SHA256SUMS.txt" "$test_root/uploaded/"
seal_release_draft "$tag" "$sha" "$test_root/release fixture.exe" "$test_root/SHA256SUMS.txt"
cat > "$test_root/expected-verification.txt" <<EOF
$sha
2f5836e0eb3728420cc217234b20d8f2ce544bd135b93dcd5deb82cf6f416401  release fixture.exe
c418d1d9ef560057111d37f1ec4df42c0897a6839930a8fdb9c40ee5e09b75de  SHA256SUMS.txt
EOF
cmp "$test_root/expected-verification.txt" "$test_root/uploaded/release-verification.txt"
mkdir "$test_root/verified" "$test_root/legacy-verified" "$test_root/replaced"
verify_release_draft_assets "$tag" "$sha" "$test_root/verified" 2 '*.exe' SHA256SUMS.txt

LC_ALL=C sed -E 's/^([0-9a-f]{64})  /\1 */' "$test_root/expected-verification.txt" \
	> "$test_root/uploaded/release-verification.txt"
verify_release_draft_assets "$tag" "$sha" "$test_root/legacy-verified" 2 '*.exe' SHA256SUMS.txt

printf 'unverified build\n' > "$test_root/uploaded/release fixture.exe"
if verify_release_draft_assets "$tag" "$sha" "$test_root/replaced" 2 '*.exe' SHA256SUMS.txt; then
	echo "A changed release asset was accepted." >&2
	exit 1
fi

publish_release_draft "$tag" "$sha"
publish_release_draft "$tag" "$sha"
test "$(grep -c 'release edit' "$test_root/calls")" = 1

tag=v1.8.0
printf '%s\tfalse\ttrue\n' "$sha" > "$test_root/draft"
rm -- "$test_root/tag"
publish_release_draft "$tag" "$sha"
test "$(grep -c 'release edit' "$test_root/calls")" = 2
