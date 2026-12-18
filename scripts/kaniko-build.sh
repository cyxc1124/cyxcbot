#!/bin/sh
# GitLab Kaniko 作业入口。逻辑放在文件里，避免 CI YAML 被 eval 时把 $( / \( 拆坏。
set -eu

kaniko_config_dir="${KANIKO_CONFIG_DIR:-/kaniko/.docker}"
kaniko_executor="${KANIKO_EXECUTOR:-/kaniko/executor}"
mkdir -p "${kaniko_config_dir}"

extract_lock_version() {
	pkg="$1"
	lockfile="$2"
	[ -f "${lockfile}" ] || return 0
	awk -v target="\"${pkg}\":" '
		$1 == target && $2 == "{" { in_pkg = 1; next }
		in_pkg && /^    }/ { in_pkg = 0 }
		in_pkg && $1 == "\"version\":" {
			ver = $2
			gsub(/[",]/, "", ver)
			print ver
			exit
		}
	' "${lockfile}"
}

gitlab_image="${CI_REGISTRY_IMAGE:?}"
dest="--destination ${gitlab_image}:${CI_COMMIT_SHORT_SHA:?}"
if [ -n "${CI_COMMIT_TAG:-}" ]; then
	dest="${dest} --destination ${gitlab_image}:${CI_COMMIT_TAG}"
else
	dest="${dest} --destination ${gitlab_image}:${CI_COMMIT_REF_SLUG:?}"
fi

# GitLab 仅同步发行 tag（不再同步 main），仅稳定语义版本 tag（如 v3.3.5）更新 :latest；
# 预发布或非标准 tag（如 v3.4.0-rc.1、v3.4.0rc1、vtest）不覆盖 :latest。
add_latest=0
if [ -n "${CI_DEFAULT_BRANCH:-}" ] && [ "${CI_COMMIT_BRANCH:-}" = "${CI_DEFAULT_BRANCH}" ]; then
	add_latest=1
elif [ -n "${CI_COMMIT_TAG:-}" ] && printf '%s' "${CI_COMMIT_TAG}" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+$'; then
	add_latest=1
fi
if [ "${add_latest}" = "1" ]; then
	dest="${dest} --destination ${gitlab_image}:latest"
fi

printf '{"auths":{"%s":{"username":"%s","password":"%s"}}}\n' \
	"${CI_REGISTRY:?}" "${CI_REGISTRY_USER:?}" "${CI_REGISTRY_PASSWORD:?}" \
	>"${kaniko_config_dir}/config.json"

echo "Destinations:${dest}"

lockfile="${CI_PROJECT_DIR:?}/web/package-lock.json"
react_version="$(extract_lock_version "node_modules/react" "${lockfile}")"
tailwind_version="$(extract_lock_version "node_modules/tailwindcss" "${lockfile}")"
echo "React Version: ${react_version:-N/A}"
echo "Tailwind Version: ${tailwind_version:-N/A}"

# 内网 Registry 不走代理，否则 push GitLab 会失败
_internal="localhost,127.0.0.1,gitlab.cyxc.club,registry.gitlab.cyxc.club,.cyxc.club"
if [ -n "${HTTP_PROXY:-}${HTTPS_PROXY:-}${http_proxy:-}${https_proxy:-}${ALL_PROXY:-}${all_proxy:-}" ]; then
	if [ -n "${NO_PROXY:-}" ]; then
		NO_PROXY="${NO_PROXY},${_internal}"
	else
		NO_PROXY="${_internal}"
	fi
	no_proxy="${NO_PROXY}"
	export NO_PROXY no_proxy
fi

proxy_args=""
for name in HTTP_PROXY HTTPS_PROXY NO_PROXY ALL_PROXY http_proxy https_proxy no_proxy all_proxy; do
	eval "val=\${${name}:-}"
	[ -z "${val}" ] && continue
	proxy_args="${proxy_args} --build-arg ${name}=${val}"
done
if [ -n "${proxy_args}" ]; then
	echo "Passing proxy build-args"
else
	echo "No proxy env, build without proxy"
fi

# shellcheck disable=SC2086
exec "${kaniko_executor}" \
	--context "${CI_PROJECT_DIR:?}" \
	--dockerfile "${CI_PROJECT_DIR}/Dockerfile" \
	--build-arg "GIT_TAG=${CI_COMMIT_TAG:-}" \
	--build-arg "GIT_COMMIT=${CI_COMMIT_SHA:?}" \
	--build-arg "GIT_BRANCH=${CI_COMMIT_BRANCH:-}" \
	--build-arg "BUILD_TIME=${CI_JOB_STARTED_AT:-}" \
	--build-arg "BUILD_NUMBER=${CI_PIPELINE_IID:?}" \
	--build-arg "REACT_VERSION=${react_version}" \
	--build-arg "TAILWIND_VERSION=${tailwind_version}" \
	${proxy_args} \
	--cache=true \
	--cache-repo="${gitlab_image}/cache" \
	--compressed-caching=false \
	${dest}
