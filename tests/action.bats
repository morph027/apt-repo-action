#!/usr/bin/env bats
# Static checks: linters and consistency of action.yml, mise.toml and README (the action.yml <-> Python code
# contract is tested by tests/unit/test_action_contract.py).

setup() {
    load test_helper
    cd "${ROOT}" || return 1
}

# input/output names of a markdown table section: table_names <section header>
table_names() {
    # shellcheck disable=SC2016
    sed -n "/^## $1/,/^## /p" README.md | grep -o '^| `[a-z0-9-]*`' | tr -d '|` ' | sort
}

action_inputs() {
    yq -r '.inputs | keys | .[]' action.yml | sort
}

@test "yamllint" {
    require yamllint
    run -0 yamllint --strict action.yml .pre-commit-config.yaml .github/workflows
}

@test "jactionlint" {
    require jactionlint
    run -0 jactionlint --profile correctness .github/workflows/*.yml
}

@test "every input is used" {
    require yq
    mapfile -t inputs < <(action_inputs)
    [[ "${#inputs[@]}" -gt 0 ]]
    for input in "${inputs[@]}"; do
        yq -r '.runs.steps[] | (.with // {}, .env // {}) | .[]' action.yml | grep -qF "inputs.${input} }}" || {
            echo "input ${input} is not used"
            return 1
        }
    done
}

@test "every referenced input is declared" {
    require yq
    mapfile -t inputs < <(action_inputs)
    mapfile -t refs < <(grep -o 'inputs\.[a-z0-9-]*' action.yml | cut -d. -f2 | sort -u)
    for ref in "${refs[@]}"; do
        [[ " ${inputs[*]} " == *" ${ref} "* ]] || {
            echo "input ${ref} is referenced but not declared"
            return 1
        }
    done
}

@test "README documents exactly the inputs" {
    require yq
    diff <(action_inputs) <(table_names Inputs)
}

@test "action installs the nfpm version the tests use" {
    require yq
    mise_version="$(sed -n 's/^nfpm = "\(.*\)"$/\1/p' mise.toml)"
    [[ -n "${mise_version}" ]]
    [[ "$(yq -r '.runs.steps[] | select(.with.repository == "goreleaser/nfpm") | .with.tag' action.yml)" == "v${mise_version}" ]]
}

@test "README default values match action.yml defaults" {
    require yq
    mapfile -t inputs < <(yq -r '.inputs | to_entries | .[] | select(.value.default != null) | .key' action.yml)
    for input in "${inputs[@]}"; do
        default="$(yq -r ".inputs.\"${input}\".default" action.yml)"
        grep -qF "| \`${input}\` | \`false\` | \`${default}\` |" README.md || {
            echo "README default of ${input} does not match ${default}"
            return 1
        }
    done
}
