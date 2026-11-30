#!/usr/bin/env bash
# Plays the portal for one task request, from infra-son01:
#   build the request JSON -> upload it to the request bucket -> call Cloud Run /provision
#   -> (with --watch) poll GET /requests/<id> until the task is ready.
# The request number is chosen automatically.
#
# Usage (infra-son01, repository root):
#   ./03.sandbox_deploy/run-request.sh test-task01-general.json
#   ./03.sandbox_deploy/run-request.sh test-task11-sa.json --watch
#
# Optional environment overrides: JUPYTER_IMAGE_NAME, JUPYTER_IMAGE_TAG, BILLING_ACCOUNT,
# CALLER_SA (the account that calls Cloud Run, i.e. the portal's identity).
set -euo pipefail

EXAMPLE="${1:?usage: $0 <example file in 03.sandbox_deploy/03.1.request/examples/> [--watch]}"
WATCH="${2:-}"
SBX_GKE_PROJECT="gcp-sbx-gke01"
REGION="asia-northeast3"
ADMIN_ACCOUNT="user01@sonmap.net"
TF_MANAGER="tf-manager@gcp-sbx-gke01.iam.gserviceaccount.com"
CALLER_SA="${CALLER_SA:-sbx-manager@gcp-sbx-gke01.iam.gserviceaccount.com}"
BUNDLE_BUCKET="gcp-sbx-gke01-sbxtest01-bundles"
REQUEST_BUCKET="gcp-sbx-gke01-sbxtest01-requests"
AR_REPO="asia-northeast3-docker.pkg.dev/gcp-prod-edp-edge-509423/ar-sbxtest01-platform"
JUPYTER_IMAGE_NAME="${JUPYTER_IMAGE_NAME:-sbxtest01-jupyter-test}"
JUPYTER_IMAGE_TAG="${JUPYTER_IMAGE_TAG:-v1}"
BILLING_ACCOUNT="${BILLING_ACCOUNT:-019BE7-53DD39-AF5098}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="${ROOT}/03.sandbox_deploy/03.1.request/examples/${EXAMPLE}"
[ -f "${SRC}" ] || { echo "예시 파일 없음: ${SRC}"; exit 1; }
cd "${ROOT}"
mkdir -p .local

TASK="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["task"]["name"])' "${SRC}")"
PREFIX="REQ-TEST-$(echo "${TASK}" | tr '[:lower:]' '[:upper:]')"

echo "== 1/5 최신 릴리스"
RELEASE_ID="$(gcloud storage ls -l "gs://${BUNDLE_BUCKET}/platform-releases/*/release.json" --account="${ADMIN_ACCOUNT}" \
  | grep release.json | sort -k2 | tail -n1 | sed -E 's#.*/platform-releases/([^/]+)/release.json#\1#')"
[ -n "${RELEASE_ID}" ] || { echo "게시된 릴리스가 없습니다 → README 1번"; exit 1; }
gcloud storage cat "gs://${BUNDLE_BUCKET}/platform-releases/${RELEASE_ID}/release.json" \
  --account="${ADMIN_ACCOUNT}" > .local/release.json
echo "RELEASE_ID=${RELEASE_ID}"

echo "== 2/5 이미지 digest"
JUPYTER_DIGEST="$(gcloud artifacts docker images describe "${AR_REPO}/${JUPYTER_IMAGE_NAME}:${JUPYTER_IMAGE_TAG}" \
  --account="${ADMIN_ACCOUNT}" --impersonate-service-account="${TF_MANAGER}" \
  --format='value(image_summary.digest)' 2>/dev/null || true)"
[[ "${JUPYTER_DIGEST}" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "이미지 ${JUPYTER_IMAGE_NAME}:${JUPYTER_IMAGE_TAG} 없음 → README 2-0"; exit 1; }
echo "JUPYTER_DIGEST=${JUPYTER_DIGEST}"

echo "== 3/5 다음 요청 번호"
LAST="$(gcloud storage ls "gs://${REQUEST_BUCKET}/approved/" --account="${ADMIN_ACCOUNT}" 2>/dev/null \
  | sed -nE "s#.*/approved/${PREFIX}-([0-9]{3})/#\1#p" | sort -n | tail -n1)"
REQUEST_ID="${PREFIX}-$(printf '%03d' $((10#${LAST:-0} + 1)))"
echo "REQUEST_ID=${REQUEST_ID}"

echo "== 4/5 요청 파일 · 점검"
OUT=".local/${REQUEST_ID}.json"
python3 - "${SRC}" .local/release.json "${REQUEST_ID}" "${AR_REPO}/${JUPYTER_IMAGE_NAME}@${JUPYTER_DIGEST}" "${OUT}" "${BILLING_ACCOUNT}" <<'PY'
import json, re, sys
src, rel, req_id, image, out, billing = sys.argv[1:]
request = json.load(open(src))
release = json.load(open(rel))
request["request_id"] = req_id
request["workload"]["containers"][0]["image"] = image
request["project"]["billing_account"] = billing
request["source"] = {k: release[k] for k in ("release_id", "archive_uri", "generation", "sha256")}
assert re.fullmatch(r"[a-z0-9./_:-]+@sha256:[0-9a-f]{64}", image), image
assert not billing.startswith("000000"), billing
json.dump(request, open(out, "w"), indent=2, ensure_ascii=False)
for key in ("request_id",):
    print(f"{key:16}: {request[key]}")
print(f"{'image':16}: {image}")
print(f"{'billing_account':16}: {billing}")
print(f"{'release_id':16}: {request['source']['release_id']}")
PY

echo "== 5/5 업로드 · Cloud Run 호출 (포탈이 하는 두 가지)"
REQUEST_URI="gs://${REQUEST_BUCKET}/approved/${REQUEST_ID}/request.json"
gcloud storage cp --if-generation-match=0 "${OUT}" "${REQUEST_URI}" --account="${ADMIN_ACCOUNT}"
PROVISIONER_URL="$(gcloud run services describe run-sbxtest01-provisioner --project="${SBX_GKE_PROJECT}" \
  --region="${REGION}" --account="${ADMIN_ACCOUNT}" --impersonate-service-account="${TF_MANAGER}" \
  --format='value(status.url)' 2>/dev/null)"
ID_TOKEN="$(gcloud auth print-identity-token --account="${ADMIN_ACCOUNT}" \
  --impersonate-service-account="${CALLER_SA}" --audiences="${PROVISIONER_URL}" 2>/dev/null)"
RESPONSE="$(curl -sS -X POST "${PROVISIONER_URL}/provision" \
  -H "Authorization: Bearer ${ID_TOKEN}" -H "Content-Type: application/json" \
  -d "{\"request_id\":\"${REQUEST_ID}\"}" -w '\n%{http_code}')"
HTTP_CODE="$(echo "${RESPONSE}" | tail -n1)"
echo "${RESPONSE}" | sed '$d'
echo "HTTP ${HTTP_CODE}"
case "${HTTP_CODE}" in
  202) echo "→ 접수 완료. 상태 조회: ./03.sandbox_deploy/request-status.sh ${REQUEST_ID} --watch" ;;
  400) echo "→ 요청 거절. 위 error 를 확인하세요."
       echo "   error 가 'approved_json_uri' · 'generation' · 'sha256' 이면 Cloud Run 이 예전 버전입니다 → README 1번(릴리스 게시) 후 다시."
       exit 1 ;;
  401|403) echo "→ 호출 권한 없음. ${CALLER_SA} 의 roles/run.invoker (1차 3-21) 와 user01 의 가장 권한(1-8)을 확인하세요."; exit 1 ;;
  *) echo "→ 호출 실패"; exit 1 ;;
esac
if [ "${WATCH}" = "--watch" ]; then
  exec "${ROOT}/03.sandbox_deploy/request-status.sh" "${REQUEST_ID}" --watch
fi
