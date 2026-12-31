import gzip
import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlparse

import requests
from dotenv import load_dotenv
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import Status, StatusCode

from braintest_suite.config import load_config
from braintest_suite.util import http_client


def _otlp_json_payload(
    trace_id: str,
    span_id: str,
    span_name: str,
    start_time: int,
    end_time: int,
) -> dict[str, Any]:
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "braintest-functional"}},
                    ],
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "braintest-suite.functional-test"},
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": span_id,
                                "name": span_name,
                                "kind": 1,
                                "startTimeUnixNano": str(start_time),
                                "endTimeUnixNano": str(end_time),
                                "attributes": [
                                    {"key": "test.suite", "value": {"stringValue": "functionaltest"}},
                                ],
                                "status": {"code": 1},
                            },
                        ],
                    },
                ],
            },
        ],
    }


def _otlp_protobuf_payload(span_name: str) -> bytes:
    provider = TracerProvider(
        resource=Resource.create({"service.name": "braintest-functional"}),
    )
    try:
        tracer = provider.get_tracer("braintest-suite.functional-test")
        with tracer.start_as_current_span(span_name) as span:
            span.set_attribute("test.suite", "functionaltest")
            span.set_status(Status(StatusCode.OK))
        return encode_spans([span]).SerializeToString()
    finally:
        provider.shutdown()


def _otel_partial_success_error(content_type: str, body: dict[str, Any], response: requests.Response) -> str | None:
    if content_type == "application/x-protobuf":
        parsed = ExportTraceServiceResponse()
        try:
            parsed.ParseFromString(response.content or b"")
        except Exception:
            return "OTEL protobuf response could not be decoded"
        rejected = parsed.partial_success.rejected_spans
        error_message = parsed.partial_success.error_message
    else:
        partial = body.get("partialSuccess")
        if partial is None:
            partial = body.get("partial_success")
        if not isinstance(partial, dict):
            return None
        raw_rejected = partial.get("rejectedSpans", partial.get("rejected_spans", 0))
        try:
            rejected = int(raw_rejected)
        except (TypeError, ValueError):
            return None
        error_message = partial.get("errorMessage") or partial.get("error_message") or ""

    if rejected <= 0:
        return None
    details = f"OTEL partialSuccess rejected {rejected} span(s)"
    if error_message:
        details = f"{details}: {error_message}"
    return details[:200]


@dataclass
class ApiCallRecord:
    call: str
    method: str
    endpoint: str
    status: str
    status_code: int | None
    details: str


class FunctionalTestRunner:
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = config if isinstance(config, dict) else {}
        self._records: list[ApiCallRecord] = []
        self._resource_ids: dict[str, str] = {}
        self._attachment_reference: dict[str, str] | None = None
        self._suffix = uuid.uuid4().hex[:8]

        braintrust_cfg = self._config.get("braintrust", {})
        if not isinstance(braintrust_cfg, dict):
            print("[functionaltest] 'braintrust' section is missing or invalid.")
            braintrust_cfg = {}

        functional_cfg = self._config.get("functionaltest", {})
        if not isinstance(functional_cfg, dict):
            print("[functionaltest] 'functionaltest' section is missing or invalid.")
            functional_cfg = {}

        api_url = braintrust_cfg.get("api_url")
        self._api_base_url = ""
        if isinstance(api_url, str):
            self._api_base_url = api_url.rstrip("/")
            if self._api_base_url.endswith("/v1"):
                self._api_base_url = self._api_base_url[:-3]
        else:
            print("[functionaltest] Missing required config 'braintrust.api_url'.")

        self._project_name_base = braintrust_cfg.get("project_name")
        if not self._project_name_base:
            self._project_name_base = "functional-test-project"
            print("[functionaltest] Missing config 'braintrust.project_name'. Using default: functional-test-project")

        self._name_prefix = functional_cfg.get("name_prefix")
        if not self._name_prefix:
            self._name_prefix = "functional-test"
            print("[functionaltest] Missing config 'functionaltest.name_prefix'. Using default: functional-test")

        api_key = os.getenv("BRAINTRUST_API_KEY")
        self._headers = {
            "Authorization": f"Bearer {api_key}" if api_key else "",
            "Content-Type": "application/json",
        }

    def run(self) -> bool:
        print(f"Running functional test against {self._api_base_url}...")

        if not self._api_base_url:
            self._record(
                call="Initialize functional test",
                method="N/A",
                endpoint="N/A",
                status="FAIL",
                status_code=None,
                details="Missing required config field braintrust.api_url",
            )
            self._print_summary()
            return False

        if not os.getenv("BRAINTRUST_API_KEY"):
            self._record(
                call="Initialize functional test",
                method="N/A",
                endpoint="N/A",
                status="FAIL",
                status_code=None,
                details="Missing required environment variable BRAINTRUST_API_KEY",
            )
            self._print_summary()
            return False

        try:
            self.run_core_sequence()
        finally:
            self._cleanup_resources()
            self._print_summary()

        return not any(record.status == "FAIL" for record in self._records)

    @property
    def core_steps(self) -> list[Callable[[], None]]:
        return [
            self._create_and_read_project,
            self._upload_and_read_attachment,
            self._insert_and_fetch_project_logs,
            self._insert_and_fetch_logs3,
            self._insert_logs3_with_ingest_key,
            self._insert_and_fetch_logs3_overflow,
            self._ingest_otel_trace,
            self._create_and_read_role,
            self._create_and_read_group,
            self._create_and_read_dataset,
            self._create_and_read_experiment,
            self._create_and_read_prompt,
            self._create_and_read_acl,
            self._batch_update_acl,
            self._create_and_read_project_automation,
            self._create_and_read_project_score,
            self._create_and_read_project_tag,
            self._create_and_read_function,
            self._create_and_read_view,
            self._create_and_read_api_key,
            self._create_and_read_env_var,
            self._create_and_read_environment,
            self._patch_organization_members,
        ]

    def run_core_sequence(self) -> None:
        for step in self.core_steps:
            step()

    def _create_and_read_project(self) -> None:
        payload: dict[str, Any] = {
            "name": self._unique_name(f"{self._project_name_base}-functional"),
            "description": "Functional test project",
        }

        ok, body = self._call_api(
            call="Create project",
            method="POST",
            endpoint="/v1/project",
            payload=payload,
        )
        if not ok:
            return

        project_id = self._extract_id("project", body)
        if not project_id:
            return
        self._resource_ids["project_id"] = project_id
        _, project_body = self._call_api(
            call="Get project",
            method="GET",
            endpoint=f"/v1/project/{project_id}",
        )
        org_id = body.get("org_id") or project_body.get("org_id")
        if isinstance(org_id, str) and org_id:
            self._resource_ids["org_id"] = org_id
        else:
            self._record(
                call="Capture project organization ID",
                method="N/A",
                endpoint="N/A",
                status="FAIL",
                status_code=None,
                details="Project response did not include an org_id",
            )

    def _upload_and_read_attachment(self) -> None:
        org_id = self._resource_ids.get("org_id")
        if not org_id:
            self._skip("Create attachment upload", "POST", "/attachment", "Missing org_id")
            self._skip("Upload attachment data", "PUT", "<attachment object store>", "Not created")
            self._skip("Record attachment upload status", "POST", "/attachment/status", "Not uploaded")
            self._skip("Get attachment", "GET", "/attachment", "Not uploaded")
            self._skip("Download attachment data", "GET", "<attachment object store>", "Not uploaded")
            return

        attachment_data = b"functional test attachment\n"
        attachment_reference = {
            "type": "braintrust_attachment",
            "filename": "functional-test-attachment.txt",
            "content_type": "text/plain",
            "key": str(uuid.uuid4()),
        }
        attachment_params = {
            "key": attachment_reference["key"],
            "filename": attachment_reference["filename"],
            "content_type": attachment_reference["content_type"],
            "org_id": org_id,
        }
        ok, upload_metadata = self._call_api(
            call="Create attachment upload",
            method="POST",
            endpoint="/attachment",
            payload=attachment_params,
        )
        if not ok:
            return

        signed_url = upload_metadata.get("signedUrl")
        upload_headers = upload_metadata.get("headers")
        if not isinstance(signed_url, str) or not isinstance(upload_headers, dict):
            self._record(
                call="Validate attachment upload metadata",
                method="N/A",
                endpoint="/attachment",
                status="FAIL",
                status_code=None,
                details="Attachment upload response did not include signedUrl and headers",
            )
            return
        object_store_headers = {str(key): str(value) for key, value in upload_headers.items()}
        if "blob.core.windows.net" in signed_url:
            object_store_headers["x-ms-blob-type"] = "BlockBlob"

        if not self._call_external_api(
            call="Upload attachment data",
            method="PUT",
            endpoint="<attachment object store>",
            url=signed_url,
            data=attachment_data,
            headers=object_store_headers,
        ):
            return

        ok, _ = self._call_api(
            call="Record attachment upload status",
            method="POST",
            endpoint="/attachment/status",
            payload={
                "key": attachment_reference["key"],
                "org_id": org_id,
                "status": {"upload_status": "done"},
            },
        )
        if not ok:
            return

        ok, attachment_metadata = self._call_api(
            call="Get attachment",
            method="GET",
            endpoint="/attachment",
            query_params=attachment_params,
        )
        if not ok:
            return

        status = attachment_metadata.get("status")
        download_url = attachment_metadata.get("downloadUrl")
        if not isinstance(status, dict) or status.get("upload_status") != "done":
            self._record(
                call="Validate attachment upload status",
                method="N/A",
                endpoint="/attachment",
                status="FAIL",
                status_code=None,
                details=f"Expected attachment upload_status 'done', got {status!r}",
            )
            return
        if not isinstance(download_url, str):
            self._record(
                call="Validate attachment download metadata",
                method="N/A",
                endpoint="/attachment",
                status="FAIL",
                status_code=None,
                details="Attachment metadata response did not include downloadUrl",
            )
            return

        if not self._call_external_api(
            call="Download attachment data",
            method="GET",
            endpoint="<attachment object store>",
            url=download_url,
            expected_content=attachment_data,
        ):
            return

        self._attachment_reference = attachment_reference

    def _ingest_otel_trace(self) -> None:
        project_id = self._resource_ids.get("project_id")
        variants = (
            ("Ingest OTEL trace (JSON)", "functional.otel.trace.json", "application/json", False),
            ("Ingest OTEL trace (gzip JSON)", "functional.otel.trace.json.gzip", "application/json", True),
            ("Ingest OTEL trace (protobuf)", "functional.otel.trace.protobuf", "application/x-protobuf", False),
            (
                "Ingest OTEL trace (gzip protobuf)",
                "functional.otel.trace.protobuf.gzip",
                "application/x-protobuf",
                True,
            ),
        )
        if not project_id:
            for call, _, _, _ in variants:
                self._skip(call, "POST", "/otel/v1/traces", "Missing project_id")
            return

        for call, span_name, content_type, gzip_encoded in variants:
            payload: dict[str, Any] | None = None
            data: bytes | None = None
            if content_type == "application/json":
                start_time = time.time_ns()
                end_time = time.time_ns()
                trace_id = uuid.uuid4()
                span_id = uuid.uuid4().bytes[:8]
                payload = _otlp_json_payload(
                    trace_id.hex,
                    span_id.hex(),
                    span_name,
                    start_time,
                    end_time,
                )
                if gzip_encoded:
                    data = gzip.compress(json.dumps(payload, separators=(",", ":")).encode())
                    payload = None
            else:
                data = _otlp_protobuf_payload(span_name)
                if gzip_encoded:
                    data = gzip.compress(data)

            headers = {
                "Content-Type": content_type,
                "x-bt-parent": f"project_id:{project_id}",
            }
            if gzip_encoded:
                headers["Content-Encoding"] = "gzip"
            self._call_api(
                call=call,
                method="POST",
                endpoint="/otel/v1/traces",
                payload=payload,
                data=data,
                headers=headers,
                validate=lambda body, response, ct=content_type: _otel_partial_success_error(ct, body, response),
            )

    def _create_and_read_role(self) -> None:
        payload: dict[str, Any] = {
            "name": self._unique_name(f"{self._name_prefix}-role"),
            "description": "Functional test role",
        }

        ok, body = self._call_api(
            call="Create role",
            method="POST",
            endpoint="/v1/role",
            payload=payload,
        )
        if not ok:
            return

        role_id = self._extract_id("role", body)
        if not role_id:
            return
        self._resource_ids["role_id"] = role_id
        self._call_api(
            call="Get role",
            method="GET",
            endpoint=f"/v1/role/{role_id}",
        )

    def _create_and_read_group(self) -> None:
        payload: dict[str, Any] = {
            "name": self._unique_name(f"{self._name_prefix}-group"),
            "description": "Functional test group",
        }

        ok, body = self._call_api(
            call="Create group",
            method="POST",
            endpoint="/v1/group",
            payload=payload,
        )
        if not ok:
            return

        group_id = self._extract_id("group", body)
        if not group_id:
            return
        self._resource_ids["group_id"] = group_id
        self._call_api(
            call="Get group",
            method="GET",
            endpoint=f"/v1/group/{group_id}",
        )

    def _create_and_read_dataset(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip("Create dataset", "POST", "/v1/dataset", "Missing project_id")
            self._skip("Get dataset", "GET", "/v1/dataset/{dataset_id}", "Not created")
            return

        payload = {
            "project_id": project_id,
            "name": self._unique_name(f"{self._name_prefix}-dataset"),
            "description": "Functional test dataset",
        }
        ok, body = self._call_api(
            call="Create dataset",
            method="POST",
            endpoint="/v1/dataset",
            payload=payload,
        )
        if not ok:
            return

        dataset_id = self._extract_id("dataset", body)
        if not dataset_id:
            return
        self._resource_ids["dataset_id"] = dataset_id
        self._call_api(
            call="Get dataset",
            method="GET",
            endpoint=f"/v1/dataset/{dataset_id}",
        )

    def _create_and_read_experiment(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip("Create experiment", "POST", "/v1/experiment", "Missing project_id")
            self._skip("Get experiment", "GET", "/v1/experiment/{experiment_id}", "Not created")
            return

        payload: dict[str, Any] = {
            "project_id": project_id,
            "name": self._unique_name(f"{self._name_prefix}-experiment"),
            "description": "Functional test experiment",
            "metadata": {"suite": "functionaltest"},
        }
        dataset_id = self._resource_ids.get("dataset_id")
        if dataset_id:
            payload["dataset_id"] = dataset_id

        ok, body = self._call_api(
            call="Create experiment",
            method="POST",
            endpoint="/v1/experiment",
            payload=payload,
        )
        if not ok:
            return

        experiment_id = self._extract_id("experiment", body)
        if not experiment_id:
            return
        self._resource_ids["experiment_id"] = experiment_id
        self._call_api(
            call="Get experiment",
            method="GET",
            endpoint=f"/v1/experiment/{experiment_id}",
        )

    def _create_and_read_prompt(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip("Create prompt", "POST", "/v1/prompt", "Missing project_id")
            self._skip("Get prompt", "GET", "/v1/prompt/{prompt_id}", "Not created")
            return

        payload = {
            "project_id": project_id,
            "name": self._unique_name(f"{self._name_prefix}-prompt"),
            "slug": self._unique_slug(f"{self._name_prefix}-prompt"),
            "description": "Functional test prompt",
        }
        ok, body = self._call_api(
            call="Create prompt",
            method="POST",
            endpoint="/v1/prompt",
            payload=payload,
        )
        if not ok:
            return

        prompt_id = self._extract_id("prompt", body)
        if not prompt_id:
            return
        self._resource_ids["prompt_id"] = prompt_id
        self._call_api(
            call="Get prompt",
            method="GET",
            endpoint=f"/v1/prompt/{prompt_id}",
        )

    def _create_and_read_acl(self) -> None:
        project_id = self._resource_ids.get("project_id")
        group_id = self._resource_ids.get("group_id")

        if not project_id or not group_id:
            reason = "Missing project_id or group_id"
            self._skip("Create ACL", "POST", "/v1/acl", reason)
            self._skip("Get ACL", "GET", "/v1/acl/{acl_id}", "Not created")
            return

        payload = {
            "object_type": "project",
            "object_id": project_id,
            "group_id": group_id,
            "permission": "read",
        }
        ok, body = self._call_api(
            call="Create ACL",
            method="POST",
            endpoint="/v1/acl",
            payload=payload,
        )
        if not ok:
            return

        acl_id = self._extract_id("acl", body)
        if not acl_id:
            return
        self._resource_ids["acl_id"] = acl_id
        self._call_api(
            call="Get ACL",
            method="GET",
            endpoint=f"/v1/acl/{acl_id}",
        )

    def _batch_update_acl(self) -> None:
        project_id = self._resource_ids.get("project_id")
        group_id = self._resource_ids.get("group_id")
        if not project_id or not group_id:
            reason = "Missing project_id or group_id"
            self._skip("Batch add ACL", "POST", "/v1/acl/batch_update", reason)
            self._skip("Batch remove ACL", "POST", "/v1/acl/batch_update", reason)
            return

        acl = {
            "object_type": "project",
            "object_id": project_id,
            "group_id": group_id,
            "permission": "update",
        }
        ok, _ = self._call_api(
            call="Batch add ACL",
            method="POST",
            endpoint="/v1/acl/batch_update",
            payload={"add_acls": [acl]},
            validate=lambda body, _response: self._require_objects(body, "added_acls", "Batch add ACL"),
        )
        if not ok:
            self._skip("Batch remove ACL", "POST", "/v1/acl/batch_update", "Batch add ACL failed")
            return

        self._call_api(
            call="Batch remove ACL",
            method="POST",
            endpoint="/v1/acl/batch_update",
            payload={"remove_acls": [acl]},
            validate=lambda body, _response: self._require_objects(body, "removed_acls", "Batch remove ACL"),
        )

    def _patch_organization_members(self) -> None:
        payload: dict[str, Any] = {
            "invite_users": {
                "service_accounts": [{"name": self._unique_name(f"{self._name_prefix}-service-account")}],
            },
        }
        org_id = self._resource_ids.get("org_id")
        if org_id:
            payload["org_id"] = org_id

        _, body = self._call_api(
            call="Create service account",
            method="PATCH",
            endpoint="/v1/organization/members",
            payload=payload,
            validate=self._validate_added_service_account,
        )
        added_users = body.get("added_users") if isinstance(body, dict) else None
        service_account = added_users[0] if isinstance(added_users, list) and added_users else None
        service_account_id = service_account.get("id") if isinstance(service_account, dict) else None
        if not service_account_id:
            self._skip(
                "Remove service account",
                "PATCH",
                "/v1/organization/members",
                "Service account was not created",
            )
            return

        # Keep the id until removal succeeds so final cleanup can retry a failed PATCH.
        self._resource_ids["service_account_id"] = str(service_account_id)
        self._remove_service_account(str(service_account_id))

    def _insert_and_fetch_project_logs(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip(
                "Insert project logs events",
                "POST",
                "/v1/project_logs/{project_id}/insert",
                "Missing project_id",
            )
            self._skip(
                "Fetch project logs events",
                "GET",
                "/v1/project_logs/{project_id}/fetch",
                "Project logs were not inserted",
            )
            return
        input_data: dict[str, Any] = {"message": "functional test input"}
        if self._attachment_reference is not None:
            input_data["attachment"] = self._attachment_reference

        payload = {
            "events": [
                {
                    "id": self._unique_name("functional-project-log"),
                    "input": input_data,
                    "output": {"message": "functional test output"},
                    "metadata": {"suite": "functionaltest"},
                    "tags": ["functionaltest"],
                }
            ]
        }
        ok, _ = self._call_api(
            call="Insert project logs events",
            method="POST",
            endpoint=f"/v1/project_logs/{project_id}/insert",
            payload=payload,
        )
        if not ok:
            self._skip(
                "Fetch project logs events",
                "GET",
                "/v1/project_logs/{project_id}/fetch",
                "Project logs insert failed",
            )
            return

        self._call_api(
            call="Fetch project logs events",
            method="GET",
            endpoint=f"/v1/project_logs/{project_id}/fetch",
            query_params={"limit": 1},
        )

    def _insert_and_fetch_logs3(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip("Insert Logs3 event", "POST", "/logs3", "Missing project_id")
            self._skip(
                "Verify Logs3 event",
                "GET",
                "/v1/project_logs/{project_id}/fetch",
                "Logs3 event was not inserted",
            )
            return

        marker = self._unique_name("functional-logs3")
        payload = self._logs3_payload(self._logs3_event(project_id, marker))
        ok, _ = self._call_api(
            call="Insert Logs3 event",
            method="POST",
            endpoint="/logs3",
            payload=payload,
        )
        if not ok:
            self._skip(
                "Verify Logs3 event",
                "GET",
                "/v1/project_logs/{project_id}/fetch",
                "Logs3 event insert failed",
            )
            return
        self._wait_for_project_log(marker, "Verify Logs3 event")

    def _insert_logs3_with_ingest_key(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip("Create ingest key", "POST", "/v1/ingest_key", "Missing project_id")
            self._skip("Insert Logs3 event with ingest key", "POST", "/logs3", "Ingest key was not created")
            return

        ok, body = self._call_api(
            call="Create ingest key",
            method="POST",
            endpoint="/v1/ingest_key",
            payload={
                "project_id": project_id,
                "name": self._unique_name(f"{self._name_prefix}-ingest-key"),
            },
        )
        if not ok:
            self._skip("Insert Logs3 event with ingest key", "POST", "/logs3", "Ingest key was not created")
            return

        ingest_key_id = self._extract_id("ingest key", body)
        if not ingest_key_id:
            self._skip("Insert Logs3 event with ingest key", "POST", "/logs3", "Ingest key was not created")
            return
        self._resource_ids["ingest_key_id"] = ingest_key_id

        key_url = body.get("url")
        username = urlparse(key_url).username if isinstance(key_url, str) else None
        if not username:
            self._record(
                call="Capture ingest key",
                method="N/A",
                endpoint="/v1/ingest_key",
                status="FAIL",
                status_code=None,
                details="Create ingest key response did not include a key URL",
            )
            self._skip("Insert Logs3 event with ingest key", "POST", "/logs3", "Ingest key URL was missing")
            return

        row_id = str(uuid.uuid4())
        marker = self._unique_name("functional-ingest-key")
        self._call_api(
            call="Insert Logs3 event with ingest key",
            method="POST",
            endpoint="/logs3",
            payload={
                "rows": [
                    {
                        "id": row_id,
                        "input": {"message": marker},
                        "output": {"message": marker},
                    }
                ],
                "api_version": 2,
            },
            headers={"Authorization": f"Bearer {username}"},
            validate=lambda response_body, _response: (
                None if response_body.get("ids") == [row_id] else "Logs3 response did not echo the inserted row id"
            ),
        )

    def _insert_and_fetch_logs3_overflow(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip("Request Logs3 overflow upload", "POST", "/logs3/overflow", "Missing project_id")
            self._skip(
                "Upload Logs3 overflow payload",
                "N/A",
                "signed upload URL",
                "Logs3 overflow upload was not requested",
            )
            self._skip("Insert Logs3 overflow reference", "POST", "/logs3", "Logs3 overflow payload was not uploaded")
            self._skip(
                "Verify Logs3 overflow event",
                "GET",
                "/v1/project_logs/{project_id}/fetch",
                "Logs3 overflow event was not inserted",
            )
            return

        marker = self._unique_name("functional-logs3-overflow")
        row = self._logs3_event(project_id, marker)
        serialized_row = json.dumps(row, separators=(",", ":"))
        payload = self._logs3_payload(row)
        payload_bytes = len(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        overflow_rows = [
            {
                "object_ids": {"project_id": project_id, "log_id": "g"},
                "has_comment": False,
                "is_delete": False,
                "input_row": {"byte_size": len(serialized_row.encode("utf-8"))},
            }
        ]
        ok, upload = self._call_api(
            call="Request Logs3 overflow upload",
            method="POST",
            endpoint="/logs3/overflow",
            payload={
                "content_type": "application/json",
                "size_bytes": payload_bytes,
                "rows": overflow_rows,
            },
        )
        if not ok:
            self._skip(
                "Upload Logs3 overflow payload",
                "N/A",
                "signed upload URL",
                "Logs3 overflow upload request failed",
            )
            self._skip(
                "Insert Logs3 overflow reference",
                "POST",
                "/logs3",
                "Logs3 overflow payload was not uploaded",
            )
            self._skip(
                "Verify Logs3 overflow event",
                "GET",
                "/v1/project_logs/{project_id}/fetch",
                "Logs3 overflow event was not inserted",
            )
            return

        key = upload.get("key")
        if not isinstance(key, str):
            self._record(
                call="Upload Logs3 overflow payload",
                method="N/A",
                endpoint="signed upload URL",
                status="FAIL",
                status_code=None,
                details="Logs3 overflow response did not include a key",
            )
            self._skip(
                "Insert Logs3 overflow reference",
                "POST",
                "/logs3",
                "Logs3 overflow response did not include a key",
            )
            self._skip(
                "Verify Logs3 overflow event",
                "GET",
                "/v1/project_logs/{project_id}/fetch",
                "Logs3 overflow reference was not inserted",
            )
            return

        if not self._upload_logs3_overflow_payload(upload, payload):
            self._skip(
                "Insert Logs3 overflow reference",
                "POST",
                "/logs3",
                "Logs3 overflow payload upload failed",
            )
            self._skip(
                "Verify Logs3 overflow event",
                "GET",
                "/v1/project_logs/{project_id}/fetch",
                "Logs3 overflow event was not inserted",
            )
            return

        ok, _ = self._call_api(
            call="Insert Logs3 overflow reference",
            method="POST",
            endpoint="/logs3",
            payload={"rows": {"type": "logs3_overflow", "key": key}, "api_version": 2},
        )
        if ok:
            self._wait_for_project_log(marker, "Verify Logs3 overflow event")

    @staticmethod
    def _logs3_event(project_id: str, marker: str) -> dict[str, Any]:
        now = time.time()
        span_id = str(uuid.uuid4())
        return {
            "id": str(uuid.uuid4()),
            "span_id": span_id,
            "root_span_id": span_id,
            "project_id": project_id,
            "log_id": "g",
            "input": {"message": marker},
            "output": {"message": marker},
            "metadata": {"suite": "functionaltest", "transport": "logs3"},
            "span_attributes": {"name": "functional-logs3", "type": "eval"},
            "metrics": {"start": now, "end": now},
        }

    @staticmethod
    def _logs3_payload(row: dict[str, Any]) -> dict[str, Any]:
        return {"rows": [row], "api_version": 2}

    def _upload_logs3_overflow_payload(self, upload: dict[str, Any], payload: dict[str, Any]) -> bool:
        method = upload.get("method")
        signed_url = upload.get("signedUrl")
        headers = upload.get("headers")
        fields = upload.get("fields")
        if method not in {"PUT", "POST"} or not isinstance(signed_url, str):
            self._record(
                call="Upload Logs3 overflow payload",
                method=str(method or "N/A"),
                endpoint="signed upload URL",
                status="FAIL",
                status_code=None,
                details="Invalid Logs3 overflow upload response",
            )
            return False

        has_valid_upload_parameters = (method == "PUT" and isinstance(headers, dict)) or (
            method == "POST" and isinstance(fields, dict)
        )
        if not has_valid_upload_parameters:
            self._record(
                call="Upload Logs3 overflow payload",
                method=method,
                endpoint="signed upload URL",
                status="FAIL",
                status_code=None,
                details="Invalid Logs3 overflow upload headers or fields",
            )
            return False

        headers = headers if isinstance(headers, dict) else {}
        fields = fields if isinstance(fields, dict) else {}

        serialized_payload = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        try:
            if method == "PUT":
                response = requests.put(signed_url, headers=headers, data=serialized_payload, timeout=30)
            else:
                content_type = fields.get("Content-Type", "application/json")
                upload_headers = {key: value for key, value in headers.items() if key.lower() != "content-type"}
                response = requests.post(
                    signed_url,
                    headers=upload_headers,
                    data=fields,
                    files={"file": ("logs3.json", serialized_payload, content_type)},
                    timeout=30,
                )
            response.raise_for_status()
        except requests.exceptions.RequestException as exc:
            response = getattr(exc, "response", None)
            self._record(
                call="Upload Logs3 overflow payload",
                method=method,
                endpoint="signed upload URL",
                status="FAIL",
                status_code=response.status_code if response is not None else None,
                details=self._format_exception(exc),
            )
            return False

        self._record(
            call="Upload Logs3 overflow payload",
            method=method,
            endpoint="signed upload URL",
            status="PASS",
            status_code=response.status_code,
            details="OK",
        )
        return True

    def _wait_for_project_log(self, marker: str, call: str) -> None:
        endpoint = f"/v1/project_logs/{self._resource_ids['project_id']}/fetch"
        deadline = time.monotonic() + 30
        last_error = ""
        status_code = None

        while time.monotonic() < deadline:
            try:
                response = http_client(
                    method="GET",
                    url=f"{self._api_base_url}{endpoint}?{urlencode({'limit': 100})}",
                    headers=self._headers,
                )
                status_code = response.status_code
                if self._contains_value(self._parse_json(response), marker):
                    self._record(
                        call=call,
                        method="GET",
                        endpoint=f"{endpoint}?limit=100",
                        status="PASS",
                        status_code=status_code,
                        details="Event found",
                    )
                    return
                last_error = "Event not present in fetch response"
            except requests.exceptions.RequestException as exc:
                response = getattr(exc, "response", None)
                status_code = response.status_code if response is not None else None
                last_error = self._format_exception(exc)
            time.sleep(1)

        self._record(
            call=call,
            method="GET",
            endpoint=f"{endpoint}?limit=100",
            status="FAIL",
            status_code=status_code,
            details=last_error or "Timed out waiting for event",
        )

    @staticmethod
    def _contains_value(value: Any, expected: str) -> bool:
        if isinstance(value, dict):
            return any(FunctionalTestRunner._contains_value(item, expected) for item in value.values())
        if isinstance(value, list):
            return any(FunctionalTestRunner._contains_value(item, expected) for item in value)
        return value == expected

    def _create_and_read_project_automation(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip(
                "Create project automation",
                "POST",
                "/v1/project_automation",
                "Missing project_id",
            )
            self._skip(
                "Get project automation",
                "GET",
                "/v1/project_automation/{project_automation_id}",
                "Not created",
            )
            return

        payload = {
            "project_id": project_id,
            "name": self._unique_name(f"{self._name_prefix}-automation"),
            "description": "Functional test project automation",
            "config": {
                "event_type": "logs",
                "btql_filter": "TRUE",
                "interval_seconds": 60,
                "action": {
                    "type": "webhook",
                    "url": "https://example.com/braintrust-functional-test",
                },
            },
        }
        ok, body = self._call_api(
            call="Create project automation",
            method="POST",
            endpoint="/v1/project_automation",
            payload=payload,
        )
        if not ok:
            return

        automation_id = self._extract_id("project_automation", body)
        if not automation_id:
            return
        self._resource_ids["project_automation_id"] = automation_id
        self._call_api(
            call="Get project automation",
            method="GET",
            endpoint=f"/v1/project_automation/{automation_id}",
        )

    def _create_and_read_project_score(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip(
                "Create project score",
                "POST",
                "/v1/project_score",
                "Missing project_id",
            )
            self._skip(
                "Get project score",
                "GET",
                "/v1/project_score/{project_score_id}",
                "Not created",
            )
            return

        payload = {
            "project_id": project_id,
            "name": self._unique_name(f"{self._name_prefix}-score"),
            "description": "Functional test score",
            "score_type": "slider",
        }
        ok, body = self._call_api(
            call="Create project score",
            method="POST",
            endpoint="/v1/project_score",
            payload=payload,
        )
        if not ok:
            return

        score_id = self._extract_id("project_score", body)
        if not score_id:
            return
        self._resource_ids["project_score_id"] = score_id
        self._call_api(
            call="Get project score",
            method="GET",
            endpoint=f"/v1/project_score/{score_id}",
        )

    def _create_and_read_project_tag(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip("Create project tag", "POST", "/v1/project_tag", "Missing project_id")
            self._skip(
                "Get project tag",
                "GET",
                "/v1/project_tag/{project_tag_id}",
                "Not created",
            )
            return

        payload = {
            "project_id": project_id,
            "name": self._unique_name(f"{self._name_prefix}-tag"),
            "description": "Functional test project tag",
            "color": "#3B82F6",
        }
        ok, body = self._call_api(
            call="Create project tag",
            method="POST",
            endpoint="/v1/project_tag",
            payload=payload,
        )
        if not ok:
            return

        tag_id = self._extract_id("project_tag", body)
        if not tag_id:
            return
        self._resource_ids["project_tag_id"] = tag_id
        self._call_api(
            call="Get project tag",
            method="GET",
            endpoint=f"/v1/project_tag/{tag_id}",
        )

    def _create_and_read_function(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip("Create function", "POST", "/v1/function", "Missing project_id")
            self._skip("Get function", "GET", "/v1/function/{function_id}", "Not created")
            return

        payload = {
            "project_id": project_id,
            "name": self._unique_name(f"{self._name_prefix}-function"),
            "slug": self._unique_slug(f"{self._name_prefix}-function"),
            "description": "Functional test function",
            "function_data": {"type": "prompt"},
        }
        ok, body = self._call_api(
            call="Create function",
            method="POST",
            endpoint="/v1/function",
            payload=payload,
        )
        if not ok:
            return

        function_id = self._extract_id("function", body)
        if not function_id:
            return
        self._resource_ids["function_id"] = function_id
        self._call_api(
            call="Get function",
            method="GET",
            endpoint=f"/v1/function/{function_id}",
        )

    def _create_and_read_view(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip("Create view", "POST", "/v1/view", "Missing project_id")
            self._skip("Get view", "GET", "/v1/view/{view_id}", "Not created")
            return

        payload = {
            "object_type": "project",
            "object_id": project_id,
            "view_type": "logs",
            "name": self._unique_name(f"{self._name_prefix}-view"),
        }
        ok, body = self._call_api(
            call="Create view",
            method="POST",
            endpoint="/v1/view",
            payload=payload,
        )
        if not ok:
            self._skip("Get view", "GET", "/v1/view/{view_id}", "View not created")
            return

        view_id = self._extract_id("view", body)
        if not view_id:
            return
        self._resource_ids["view_id"] = view_id
        self._call_api(
            call="Get view",
            method="GET",
            endpoint=f"/v1/view/{view_id}",
            query_params={"object_type": "project", "object_id": project_id},
        )

    def _create_and_read_api_key(self) -> None:
        payload: dict[str, Any] = {"name": self._unique_name(f"{self._name_prefix}-api-key")}

        ok, body = self._call_api(
            call="Create API key",
            method="POST",
            endpoint="/v1/api_key",
            payload=payload,
        )
        if not ok:
            return

        api_key_id = self._extract_id("api_key", body)
        if not api_key_id:
            return
        self._resource_ids["api_key_id"] = api_key_id
        self._call_api(
            call="Get API key",
            method="GET",
            endpoint=f"/v1/api_key/{api_key_id}",
        )

    def _create_and_read_env_var(self) -> None:
        project_id = self._resource_ids.get("project_id")
        if not project_id:
            self._skip("Create env var", "POST", "/v1/env_var", "Missing project_id")
            self._skip("Get env var", "GET", "/v1/env_var/{env_var_id}", "Not created")
            return

        payload = {
            "object_type": "project",
            "object_id": project_id,
            "name": self._unique_env_var_name(f"{self._name_prefix}_ENV_VAR"),
            "value": "functional_test_value",
        }
        ok, body = self._call_api(
            call="Create env var",
            method="POST",
            endpoint="/v1/env_var",
            payload=payload,
        )
        if not ok:
            return

        env_var_id = self._extract_id("env_var", body)
        if not env_var_id:
            return
        self._resource_ids["env_var_id"] = env_var_id
        self._call_api(
            call="Get env var",
            method="GET",
            endpoint=f"/v1/env_var/{env_var_id}",
        )

    def _create_and_read_environment(self) -> None:
        payload = {
            "name": self._unique_name(f"{self._name_prefix}-environment"),
            "slug": self._unique_slug(f"{self._name_prefix}-environment"),
            "description": "Functional test environment",
        }
        ok, body = self._call_api(
            call="Create environment",
            method="POST",
            endpoint="/environment",
            payload=payload,
        )
        if not ok:
            return

        environment_id = self._extract_id("environment", body)
        if not environment_id:
            return

        self._resource_ids["environment_id"] = environment_id
        self._call_api(
            call="Get environment",
            method="GET",
            endpoint=f"/environment/{environment_id}",
        )

    def _cleanup_resources(self) -> None:
        if not self._resource_ids:
            print("No resources were created, cleanup skipped.")
            return

        print("Cleaning up created resources...")

        service_account_id = self._resource_ids.get("service_account_id")
        if service_account_id:
            self._remove_service_account(service_account_id)

        cleanup_steps = [
            ("env_var_id", "Delete env var", "/v1/env_var/{id}"),
            ("environment_id", "Delete environment", "/environment/{id}"),
            ("api_key_id", "Delete API key", "/v1/api_key/{id}"),
            ("view_id", "Delete view", "/v1/view/{id}"),
            ("function_id", "Delete function", "/v1/function/{id}"),
            ("project_tag_id", "Delete project tag", "/v1/project_tag/{id}"),
            ("project_score_id", "Delete project score", "/v1/project_score/{id}"),
            (
                "project_automation_id",
                "Delete project automation",
                "/v1/project_automation/{id}",
            ),
            ("acl_id", "Delete ACL", "/v1/acl/{id}"),
            ("prompt_id", "Delete prompt", "/v1/prompt/{id}"),
            ("experiment_id", "Delete experiment", "/v1/experiment/{id}"),
            ("dataset_id", "Delete dataset", "/v1/dataset/{id}"),
            ("group_id", "Delete group", "/v1/group/{id}"),
            ("role_id", "Delete role", "/v1/role/{id}"),
            ("ingest_key_id", "Delete ingest key", "/v1/ingest_key/{id}"),
            ("project_id", "Delete project", "/v1/project/{id}"),
        ]

        for resource_key, call_name, endpoint_template in cleanup_steps:
            resource_id = self._resource_ids.get(resource_key)
            if not resource_id:
                self._skip(
                    call_name,
                    "DELETE",
                    endpoint_template,
                    f"{resource_key} not created",
                )
                continue

            endpoint = endpoint_template.format(id=resource_id)
            payload = None
            if resource_key == "view_id":
                project_id = self._resource_ids.get("project_id")
                if not project_id:
                    self._skip(
                        call_name,
                        "DELETE",
                        endpoint_template,
                        "project_id not available for view delete payload",
                    )
                    continue
                payload = {"object_type": "project", "object_id": project_id}

            self._call_api(
                call=call_name,
                method="DELETE",
                endpoint=endpoint,
                payload=payload,
            )

    def _remove_service_account(self, service_account_id: str) -> None:
        payload: dict[str, Any] = {"remove_users": {"ids": [service_account_id]}}
        org_id = self._resource_ids.get("org_id")
        if org_id:
            payload["org_id"] = org_id
        removed, _ = self._call_api(
            call="Remove service account",
            method="PATCH",
            endpoint="/v1/organization/members",
            payload=payload,
            validate=lambda response_body, _response: (
                None if response_body.get("status") == "success" else "Organization members response was not successful"
            ),
        )
        if removed:
            self._resource_ids.pop("service_account_id", None)

    def _call_api(
        self,
        call: str,
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None = None,
        data: bytes | None = None,
        query_params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        validate: Callable[[dict[str, Any], requests.Response], str | None] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        query = query_params or {}
        filtered_query = {k: v for k, v in query.items() if v is not None}
        query_string = urlencode(filtered_query, doseq=True)
        full_endpoint = endpoint if not query_string else f"{endpoint}?{query_string}"
        url = f"{self._api_base_url}{endpoint}"
        if query_string:
            url = f"{url}?{query_string}"

        try:
            response = http_client(
                method=method,
                url=url,
                payload=payload,
                data=data,
                headers=self._headers | (headers or {}),
            )
            body = self._parse_json(response)
            validation_error = validate(body, response) if validate else None
            if validation_error:
                self._record(
                    call=call,
                    method=method,
                    endpoint=full_endpoint,
                    status="FAIL",
                    status_code=response.status_code,
                    details=validation_error,
                )
                return False, body
            self._record(
                call=call,
                method=method,
                endpoint=full_endpoint,
                status="PASS",
                status_code=response.status_code,
                details="OK",
            )
            return True, body
        except requests.exceptions.RequestException as exc:
            status_code = exc.response.status_code if getattr(exc, "response", None) is not None else None
            self._record(
                call=call,
                method=method,
                endpoint=full_endpoint,
                status="FAIL",
                status_code=status_code,
                details=self._format_exception(exc),
            )
            return False, {}

    def _call_external_api(
        self,
        call: str,
        method: str,
        endpoint: str,
        url: str,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        expected_content: bytes | None = None,
    ) -> bool:
        try:
            response = requests.request(method=method, url=url, data=data, headers=headers, timeout=30)
            response.raise_for_status()
            if expected_content is not None and response.content != expected_content:
                raise ValueError("Downloaded attachment data did not match the uploaded content")
            self._record(
                call=call,
                method=method,
                endpoint=endpoint,
                status="PASS",
                status_code=response.status_code,
                details="OK",
            )
            return True
        except requests.exceptions.RequestException as exc:
            status_code = exc.response.status_code if getattr(exc, "response", None) is not None else None
            self._record(
                call=call,
                method=method,
                endpoint=endpoint,
                status="FAIL",
                status_code=status_code,
                details=self._format_exception(exc),
            )
            return False
        except ValueError as exc:
            self._record(
                call=call,
                method=method,
                endpoint=endpoint,
                status="FAIL",
                status_code=None,
                details=str(exc),
            )
            return False

    @staticmethod
    def _require_objects(body: dict[str, Any], field: str, call: str) -> str | None:
        items = body.get(field)
        if isinstance(items, list) and items:
            return None
        return f"{call} response did not include {field}"

    @staticmethod
    def _validate_added_service_account(body: dict[str, Any], _response: requests.Response) -> str | None:
        if body.get("status") != "success":
            return "Organization members response was not successful"
        added_users = body.get("added_users")
        added_user = added_users[0] if isinstance(added_users, list) and added_users else None
        if not isinstance(added_user, dict) or not added_user.get("id"):
            return "Organization members response did not include the new service account"
        return None

    def _extract_id(self, resource_name: str, body: dict[str, Any]) -> str | None:
        resource_id = body.get("id") if isinstance(body, dict) else None
        if not resource_id:
            self._record(
                call=f"Capture {resource_name} ID",
                method="N/A",
                endpoint="N/A",
                status="FAIL",
                status_code=None,
                details=f"Create {resource_name} response did not include an id",
            )
            return None
        return str(resource_id)

    @staticmethod
    def _parse_json(response: requests.Response) -> dict[str, Any]:
        if not response.text:
            return {}
        try:
            parsed = response.json()
            return parsed if isinstance(parsed, dict) else {"data": parsed}
        except ValueError:
            return {}

    @staticmethod
    def _format_exception(exc: Exception) -> str:
        if isinstance(exc, requests.exceptions.RequestException):
            response = getattr(exc, "response", None)
            if response is not None:
                try:
                    data = response.json()
                    return str(data)[:200]
                except ValueError:
                    text = response.text or str(exc)
                    return text[:200]
        return str(exc)[:200]

    def _skip(self, call: str, method: str, endpoint: str, reason: str) -> None:
        self._record(
            call=call,
            method=method,
            endpoint=endpoint,
            status="SKIPPED",
            status_code=None,
            details=reason,
        )

    def _record(
        self,
        call: str,
        method: str,
        endpoint: str,
        status: str,
        status_code: int | None,
        details: str,
    ) -> None:
        self._records.append(
            ApiCallRecord(
                call=call,
                method=method,
                endpoint=endpoint,
                status=status,
                status_code=status_code,
                details=details,
            )
        )

    def _print_summary(self) -> None:
        print("\nFunctional Test API Call Results")

        headers = ["Call", "Method", "Endpoint", "Status", "Code", "Details"]
        rows = [
            [
                record.call,
                record.method,
                record.endpoint,
                record.status,
                str(record.status_code) if record.status_code is not None else "-",
                record.details,
            ]
            for record in self._records
        ]

        widths = []
        for index, header in enumerate(headers):
            content_width = max((len(row[index]) for row in rows), default=0)
            widths.append(max(len(header), content_width))

        def _format_row(values: list[str]) -> str:
            return " | ".join(value.ljust(widths[index]) for index, value in enumerate(values))

        separator = "-+-".join("-" * width for width in widths)
        print(_format_row(headers))
        print(separator)
        for row in rows:
            print(_format_row(row))

        attempted = [record for record in self._records if record.status in {"PASS", "FAIL"}]
        passed = [record for record in attempted if record.status == "PASS"]
        failed = [record for record in attempted if record.status == "FAIL"]
        skipped = [record for record in self._records if record.status == "SKIPPED"]

        pass_rate = (len(passed) / len(attempted) * 100) if attempted else 0.0
        print("\n-----Summary-----")
        print(f"Passed calls: {len(passed)}")
        print(f"Failed calls: {len(failed)}")
        print(f"Skipped calls: {len(skipped)}")
        print(f"Pass rate: {pass_rate:.2f}%")

    def _unique_name(self, prefix: str) -> str:
        return f"{prefix}-{self._suffix}"

    def _unique_slug(self, prefix: str) -> str:
        slug = self._unique_name(prefix).lower()
        slug = slug.replace("_", "-")
        return "".join(char if char.isalnum() or char == "-" else "-" for char in slug)

    def _unique_env_var_name(self, prefix: str) -> str:
        raw_name = self._unique_name(prefix).upper()
        return "".join(char if char.isalnum() or char == "_" else "_" for char in raw_name)


def run(config: dict | None = None) -> bool:
    if config is None:
        load_dotenv()
        config = load_config()
    runner = FunctionalTestRunner(config=config)
    return runner.run()


if __name__ == "__main__":
    success = run()
    raise SystemExit(0 if success else 1)
