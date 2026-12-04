#!/usr/bin/env bash
#
# Asserts that nothing committed carries a marker -- a token placed to be
# recognised later rather than to serve the code. The rule is CLAUDE.md's
# "Nothing committed carries a marker"; this is the part of it a machine sees.
#
# Two shapes are checked, both over the whole tree rather than over the files a
# commit touches. A marker that moves from one file to another is the same
# marker, and a hook looking only at the diff calls that move a clean change.
#
#   1. A comment whose entire body is one bare lowercase word, in every
#      commented language here at once. A word the tree uses as a genuine
#      one-word label is in ALLOWED_LABELS below; anything else either says
#      something about the code it sits on or is not a comment worth keeping.
#   2. Invisible and confusable characters: zero-width spaces, bidi controls,
#      word joiners, byte order marks, non-breaking spaces, and any word mixing
#      Latin letters with Greek or Cyrillic ones. None of these has a use in
#      this tree, and a reader cannot see one at all.
#
# What it cannot see is a marker chosen to read as a plausible identifier -- a
# mock named after a word that stands for nothing, a sample path recurring
# across unrelated fixtures. Those are review's to catch, and the rule binds
# whether or not this passes.
#
# Reads tracked files through git grep. No cluster, no network, no build.
set -eou pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Vendored or machine-written trees. Nothing in them is authored here, so a
# finding is noise rather than a marker. `.gitignore` files are in the list
# because their comments are section labels carried over from the upstream
# templates they are assembled from, naming tools rather than code.
# Grafana/grafana.ini is upstream's annotated example config: all but ninety of
# its lines are that prose, wrapped by somebody else.
EXCLUDED_PATHS=(
    ':!backend/api/static'
    # The generated Python client. Written by `generate-python-api` from the
    # generator's templates; nothing in it is authored here.
    ':!backend/generated/client'
    ':!sbom'
    ':!THIRD-PARTY.md'
    ':!THIRD-PARTY.lock'
    ':!*.gitignore'
    ':!Grafana/grafana.ini'
)

# A comment the tree legitimately reduces to one word: a package or component
# the lines below it configure, or an arrange/act/assert divider in a test.
# Each one names something the reader can point at, which is what tells it
# apart from a marker. Adding to this list is a visible line in a diff, and
# that review is the whole of the exception mechanism -- there is no in-file
# opt-out comment, because an opt-out on a marker is indistinguishable from the
# marker.
ALLOWED_LABELS="act
arrange
assert
assertion
assertions
bash
beat
box
crawler
elasticsearch
git
gpm
hosts
initialize
installer
kubectl
metrics
monitoring
nix
openssl
pipeline
storage
testing
utils"

# Three comment syntaxes, each against the extensions that use it. Markdown is
# deliberately absent from the hash pattern: `# word` on its own line there is
# a heading, not a comment.
HASH_COMMENT='^[[:space:]]*#[[:space:]]{0,2}[a-z]{3,24}[[:space:]]*$'
HASH_FILES=(
    '*.py' '*.sh' '*.nix' '*.yaml' '*.yml' '*.toml' '*.ini' '*.cfg' '*.conf'
    'Dockerfile*' '*/Dockerfile*' '*.bats' '*.bash' '*.zsh' '*.service'
)

SLASH_COMMENT='^[[:space:]]*//[[:space:]]{0,2}[a-z]{3,24}[[:space:]]*$'
SLASH_FILES=('*.ts' '*.tsx' '*.js' '*.jsx' '*.mjs' '*.cjs')

HTML_COMMENT='^[[:space:]]*<!--[[:space:]]{0,2}[a-z]{3,24}[[:space:]]*-->[[:space:]]*$'
HTML_FILES=('*.md' '*.html')

# Zero-width and bidi controls, word joiners, the byte order mark and the
# non-breaking space. Written as escapes so this file carries none of them.
INVISIBLE='[\x{00a0}\x{200b}-\x{200f}\x{202a}-\x{202e}\x{2060}-\x{2064}\x{feff}]'

# A Latin letter adjacent to a Greek or Cyrillic one, either way round. The
# test fixtures that are legitimately Cyrillic are whole words in one script
# and do not match; a homoglyph substituted into a Latin word always does.
MIXED_SCRIPT='(?:[A-Za-z][\x{0370}-\x{03ff}\x{0400}-\x{04ff}]|[\x{0370}-\x{03ff}\x{0400}-\x{04ff}][A-Za-z])'

usage(){
    cat <<EOF
Usage: $(basename "${0}")

Asserts that no tracked file carries a marker: a comment whose whole body is
one bare lowercase word outside the list this script holds, or an invisible or
confusable character.

OPTIONS:
  -h|--help      show this help
EOF
}

# Matches of a comment pattern across one language's files, as
# "<path>:<line>:<text>", with the allowed labels dropped.
lone_token_comments(){
    local pattern="${1}"
    shift

    local matches
    # `|| true`: git grep exits 1 for no matches, which is the passing case.
    matches="$(git -C "${REPO_ROOT}" grep --line-number -I --perl-regexp \
        -e "${pattern}" -- "${@}" "${EXCLUDED_PATHS[@]}" || true)"
    [[ -n "${matches}" ]] || return 0

    # The token is what is left once the comment syntax and the spacing around
    # it are stripped, which is also the string compared against the list.
    while IFS= read -r match; do
        local token
        token="$(sed -E 's@^[^:]*:[0-9]+:[[:space:]]*(#|//|<!--)[[:space:]]*@@; s@[[:space:]]*(-->)?[[:space:]]*$@@' <<< "${match}")"
        grep --quiet --line-regexp --fixed-strings "${token}" <<< "${ALLOWED_LABELS}" && continue
        printf '%s\n' "${match}"
    done <<< "${matches}"
}

check_lone_token_comments(){
    local findings
    findings="$(
        lone_token_comments "${HASH_COMMENT}" "${HASH_FILES[@]}"
        lone_token_comments "${SLASH_COMMENT}" "${SLASH_FILES[@]}"
        lone_token_comments "${HTML_COMMENT}" "${HTML_FILES[@]}"
    )"

    if [[ -z "${findings}" ]]; then
        echo "[*] no comment reduces to a bare token"
        return 0
    fi

    echo >&2 "[!] Error: a comment's whole body is one bare word, which says nothing"
    echo >&2 "    about the code it sits on:"
    printf '%s\n' "${findings}" | sed 's/^/      /' >&2
    echo >&2 ""
    echo >&2 "    Write what it means, or delete it. If the word genuinely labels the"
    echo >&2 "    lines below it, add it to ALLOWED_LABELS in $(basename "${0}")."
    return 1
}

check_characters(){
    local pattern="${1}" clear="${2}" problem="${3}" advice="${4}"
    local findings
    findings="$(git -C "${REPO_ROOT}" grep --line-number -I --perl-regexp \
        -e "${pattern}" -- . "${EXCLUDED_PATHS[@]}" || true)"

    if [[ -z "${findings}" ]]; then
        echo "[*] ${clear}"
        return 0
    fi

    echo >&2 "[!] Error: ${problem}"
    # Only the locations: printing the lines would print the characters.
    printf '%s\n' "${findings}" | cut -d: -f1,2 | sed 's/^/      /' >&2
    echo >&2 ""
    echo >&2 "    ${advice}"
    return 1
}

main(){
    # Plain calls rather than `||`-collected: `set -e` takes the first failure,
    # and any one of them on its own is a stop.
    check_lone_token_comments
    check_characters "${INVISIBLE}" \
        "no file carries an invisible character" \
        "a file carries an invisible character, which no reader can see:" \
        "Replace it with the ordinary space, or delete it."
    check_characters "${MIXED_SCRIPT}" \
        "no word mixes Latin with Greek or Cyrillic letters" \
        "a word mixes Latin with Greek or Cyrillic letters, so it reads as one word and compares as another:" \
        "Spell the word in one script. A fixture that is Cyrillic throughout is fine."
}

while (( $# )); do
    case "${1}" in
        -h|--help)
            usage
            exit 0
        ;;
        *)
            echo >&2 "[!] Error: unknown argument: ${1}"
            usage >&2
            exit 1
        ;;
    esac
done

main
