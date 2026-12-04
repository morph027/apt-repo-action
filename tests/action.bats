#!/usr/bin/env bats
# Static checks: linters and consistency of action.yml, scripts and README.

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
    run -0 yamllint --strict action.yml keyring-nfpm.yaml .pre-commit-config.yaml .github/workflows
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

@test "every env var passed to a script is read by it" {
    require yq
    for step in import-from-apt-repo:import.sh create-apt-repo:repo.sh; do
        mapfile -t vars < <(yq -r ".runs.steps[] | select(.id == \"${step%%:*}\") | .env | keys | .[]" action.yml)
        [[ "${#vars[@]}" -gt 0 ]]
        for var in "${vars[@]}"; do
            grep -q "\${${var}[}:,]" "${step##*:}" || {
                echo "${var} is passed to ${step##*:} but not read"
                return 1
            }
        done
    done
}

@test "README documents exactly the inputs" {
    require yq
    diff <(action_inputs) <(table_names Inputs)
}

@test "import dir output of import.sh is wired to repo.sh" {
    require yq
    # the step running import.sh, its dir output feeds IMPORT_DIR of the step running repo.sh
    import_id="$(yq -r '.runs.steps[] | select(.run // "" | test("/import\.sh$")) | .id' action.yml)"
    [[ "${import_id}" == "import-from-apt-repo" ]]
    [[ "$(yq -r '.runs.steps[] | select(.run // "" | test("/repo\.sh$")) | .env.IMPORT_DIR' action.yml)" == "\${{ steps.${import_id}.outputs.dir }}" ]]
    # shellcheck disable=SC2016
    grep -q 'echo "dir=${import_dir}" >>"${GITHUB_OUTPUT}"' import.sh
    # shellcheck disable=SC2016
    grep -q 'import_dir="${IMPORT_DIR:-}"' repo.sh
}

@test "action installs the nfpm version the tests use" {
    require yq
    mise_version="$(sed -n 's/^nfpm = "\(.*\)"$/\1/p' mise.toml)"
    [[ -n "${mise_version}" ]]
    [[ "$(yq -r '.runs.steps[] | select(.with.repository == "goreleaser/nfpm") | .with.tag' action.yml)" == "v${mise_version}" ]]
}

@test "README documents exactly the outputs, which repo.sh writes" {
    require yq
    mapfile -t outputs < <(yq -r '.outputs | keys | .[]' action.yml | sort)
    mapfile -t documented < <(table_names Outputs)
    diff <(printf '%s\n' "${outputs[@]}") <(printf '%s\n' "${documented[@]}")
    for output in "${outputs[@]}"; do
        [[ "$(yq -r ".outputs.\"${output}\".value" action.yml)" == "\${{ steps.create-apt-repo.outputs.${output} }}" ]]
        grep -q "echo \"${output}=" repo.sh
    done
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
