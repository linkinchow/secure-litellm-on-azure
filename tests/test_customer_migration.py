import copy
import io
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from scripts.customer_migration import ROOT, STAGES, MigrationError, active_stages, fingerprint, main, parameters_for, prepare, stage_checks, stage_fingerprint, validate_config, validate_evidence, preview


def customer_config():
    subscription_id = "22222222-2222-4222-8222-222222222222"
    target_group = "rg-secure"
    target_id = f"/subscriptions/{subscription_id}/resourceGroups/{target_group}"
    return {
        "schemaVersion": 1, "environment": "test", "location": "westus",
        "azure": {"tenantId": "11111111-1111-4111-8111-111111111111", "subscriptionId": subscription_id},
        "baseDomain": "customer.invalid", "ownerEmail": "owner@customer.invalid",
        "legacy": {"resourceGroup": "rg-legacy", "aksClusterName": "old-aks", "namespace": "litellm", "postgresPvc": "pg-data"},
        "target": {"resourceGroup": target_group},
        "parameters": {"platform": {"containerRegistryName": "customerregistry", "logAnalyticsWorkspaceName": "customer-logs", "stage4Network": {"virtualNetworkName": "target-vnet"}, "stage4Aks": {"name": "new-aks"}}, "monitoring": {"logAnalyticsWorkspaceName": "legacy-logs"}, "edge": {
            "privateOrigin": {"privateLinkServiceId": target_id + "/providers/Microsoft.Network/privateLinkServices/api", "privateLinkLocation": "westus3"},
            "adminPrivateOrigin": {"privateLinkServiceId": target_id + "/providers/Microsoft.Network/privateLinkServices/admin", "privateLinkLocation": "westus3"},
            "adminAllowedCidrs": ["20.30.40.50/32"],
            "logAnalyticsWorkspaceName": "target-logs",
        }},
    }


def certificate_config():
    config = customer_config()
    config["parameters"]["platform"]["stage4Network"]["privateEndpointSubnetName"] = "snet-pe"
    config["parameters"]["certificate-vault"] = {
        "vaultName": "kv-customer-cert-test",
        "ingressReaderPrincipalId": "33333333-3333-4333-8333-333333333333",
        "certificateImporterPrincipalId": "44444444-4444-4444-8444-444444444444",
        "certificateImporterPrincipalType": "User",
        "runnerVirtualNetworkId": f"/subscriptions/{config['azure']['subscriptionId']}/resourceGroups/rg-runner/providers/Microsoft.Network/virtualNetworks/runner-vnet",
        "createPrivateDnsZone": True,
        "manageRunnerDnsLink": True,
    }
    return config


class CustomerMigrationTests(unittest.TestCase):
    def setUp(self):
        self.config = customer_config()
        self.revision = "a" * 40
        self.now = datetime(2026, 9, 7, tzinfo=timezone.utc)
        self.record = {"stage": 0, "environment": "test", "configSha256": fingerprint(self.config), "revision": self.revision, "status": "passed", "checks": list(STAGES[0][1]), "approvedBy": ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"], "observedAt": "2026-09-07T00:00:00Z", "reportUrl": "https://evidence.customer.invalid/report", "reportSha256": "b" * 64}

    def test_environment_and_target_isolation(self):
        validate_config(self.config, "test")
        with self.assertRaises(ValueError):
            validate_config(self.config, "prod")
        self.config["target"]["resourceGroup"] = "RG-LEGACY"
        with self.assertRaises(ValueError):
            validate_config(self.config, "test")

    def test_greenfield_requires_no_legacy_and_has_its_own_gates(self):
        self.config["deploymentMode"] = "greenfield"
        self.config.pop("legacy")
        self.config["parameters"].pop("monitoring")
        validate_config(self.config, "test")
        self.assertEqual(active_stages(self.config), (0, 2, 3, 4, 5, 6, 7, 8, 9))
        self.assertNotIn("backup_restore", stage_checks(0, self.config))
        self.assertIn("database_schema", stage_checks(5, self.config))
        record = {**self.record, "configSha256": fingerprint(self.config), "checks": stage_checks(0, self.config)}
        validate_evidence([record], 2, self.config, self.revision, self.now)
        with self.assertRaisesRegex(ValueError, "Prior stage evidence"):
            validate_evidence([record], 3, self.config, self.revision, self.now)
        for stage in (3, 4):
            parameters_for(self.config, stage, "platform")
        with self.assertRaisesRegex(ValueError, "does not apply"):
            parameters_for(self.config, 1, "monitoring")
        with self.assertRaisesRegex(ValueError, "does not apply"):
            validate_evidence([record], 1, self.config, self.revision, self.now)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            validate_evidence([{**record, "checks": list(STAGES[0][1])}], 2, self.config, self.revision, self.now)
        self.config["legacy"] = customer_config()["legacy"]
        with self.assertRaisesRegex(ValueError, "must omit legacy"):
            validate_config(self.config, "test")

    def test_migration_mode_still_requires_legacy_and_backup(self):
        self.config["deploymentMode"] = "migration"
        validate_config(self.config, "test")
        self.assertIn("backup_restore", stage_checks(0, self.config))
        self.config.pop("legacy")
        with self.assertRaises(ValueError):
            validate_config(self.config, "test")

    def test_native_authentication_skips_entra_stage(self):
        self.config["parameters"]["platform"]["azureOpenAIConnections"] = [{"alias": "primary", "accountName": "synthetic-model"}]
        self.config["parameters"]["platform"]["stage5Data"] = {"postgresqlDatabaseName": "litellm"}
        self.config["application"] = {"backendImage": "customerregistry.azurecr.io/litellm@sha256:" + "a" * 64, "models": [{"modelGroup": "coding", "connectionAlias": "primary", "deploymentName": "model", "id": "primary-coding", "apiVersion": "v1"}], "authentication": {"mode": "native", "adminUsername": "gateway-admin"}}
        self.config["contentAudit"] = {"mode": "native", "retentionDays": 7, "contentPolicyAccepted": True}
        validate_config(self.config, "test")
        self.assertEqual(active_stages(self.config), (0, 1, 2, 3, 4, 5, 6, 8, 9))
        self.assertIn("native_api_route_isolation", stage_checks(8, self.config))
        self.assertNotIn("guardrail_scope", stage_checks(8, self.config))
        for field in ("entra", "proxy", "auditRuntime", "auditGovernance", "observability"):
            invalid = copy.deepcopy(self.config)
            invalid[field] = {}
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "cannot retain"):
                validate_config(invalid, "test")

    def test_legacy_decommissioned_switch_scope_and_refusals(self):
        from scripts.customer_migration import legacy_decommissioned, stage_fingerprint, validate_config
        from scripts.migration_runtime import validate_action
        config = customer_config()
        self.assertFalse(legacy_decommissioned(config))
        gone = copy.deepcopy(config)
        gone["legacyDecommissioned"] = True
        self.assertTrue(legacy_decommissioned(gone))
        validate_config(gone, gone["environment"])
        for stage in range(5):
            self.assertEqual(stage_fingerprint(config, stage), stage_fingerprint(gone, stage), f"stage {stage} must not need a re-run")
        for stage in (5, 6, 8, 9):
            self.assertNotEqual(stage_fingerprint(config, stage), stage_fingerprint(gone, stage), f"stage {stage} re-runs once")
        for value in ("true", 1, None, 0):
            bad = copy.deepcopy(gone)
            bad["legacyDecommissioned"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "boolean"):
                legacy_decommissioned(bad)
        green = copy.deepcopy(gone)
        green["deploymentMode"] = "greenfield"
        with self.assertRaisesRegex(ValueError, "only to a migrated"):
            legacy_decommissioned(green)
        # Legacy components stay in the configuration as a record: changing them would invalidate Stage 1-4 receipts.
        self.assertEqual(set(gone["parameters"]), set(config["parameters"]))
        logged, logged_gone = copy.deepcopy(config), copy.deepcopy(gone)
        for item in (logged, logged_gone):
            item["parameters"]["legacy-logging"] = {}
        validate_config(logged_gone, logged_gone["environment"])
        for stage in range(5):
            self.assertEqual(stage_fingerprint(logged, stage), stage_fingerprint(logged_gone, stage), f"stage {stage} with legacy-logging kept")
        for stage, action in ((0, "backup-restore"), (1, "legacy-hardening"), (1, "legacy-access-restrict"), (1, "legacy-access-restore"), (5, "restore-target"), (1, "monitoring-onboard")):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "decommissioned"):
                validate_action(gone, stage, action)
        for stage, action in ((5, "backend-secrets"), (5, "schema-migrate"), (6, "application"), (9, "edge-bind"), (4, "monitoring-onboard")):
            with self.subTest(allowed=action):
                validate_action(gone, stage, action)

    def test_greenfield_guide_shows_initialization_without_cloud_calls(self):
        with patch.dict("os.environ", {"CUSTOMER_CONFIG_JSON": json.dumps({"deploymentMode": "greenfield"})}, clear=True), patch("sys.argv", ["migration", "--stage", "5", "--mode", "guide", "--environment", "test"]), patch("sys.stdout", new_callable=io.StringIO) as output, patch("scripts.customer_migration.subprocess.run") as cloud:
            main()
            self.assertIn("database initialization", output.getvalue())
            self.assertNotIn("pg_migration_restore", output.getvalue())
            self.assertIn("0, 2, 3, 4, 5, 6, 7, 8, 9", output.getvalue())
            cloud.assert_not_called()

    def test_placeholders_and_reserved_overrides_rejected(self):
        for mutate in (lambda config: config.update(ownerEmail="owner@example.com"), lambda config: config["parameters"]["platform"].update(deployStage5=True), lambda config: config["parameters"]["platform"].update(databasePassword="synthetic")):
            config = copy.deepcopy(self.config)
            mutate(config)
            with self.assertRaises(ValueError):
                validate_config(config, "test")

    def test_platform_flags_are_selected_by_stage(self):
        self.config["parameters"]["platform"]["stage5Data"] = {"postgresqlEntraAdministratorObjectId": "REPLACE_LATER"}
        for stage in (3, 4):
            _template, document = parameters_for(self.config, stage, "platform")
            values = {key: item["value"] for key, item in document["parameters"].items()}
            self.assertEqual(values["deployStage4"], stage >= 4)
            self.assertFalse(values["deployStage5"])
            self.assertNotIn("stage5Data", values)
            self.assertEqual(values["containerRegistryPublicNetworkAccess"], "Disabled")
        with self.assertRaises(ValueError):
            parameters_for(self.config, 5, "platform")

    def test_tenant_or_subscription_change_invalidates_evidence(self):
        self.config["azure"]["subscriptionId"] = "33333333-3333-4333-8333-333333333333"
        with self.assertRaises(ValueError):
            validate_evidence([self.record], 1, self.config, self.revision, self.now)

    def test_stage4_role_naming_is_explicit_stage_scoped_and_preserved_in_stage5(self):
        original = copy.deepcopy(self.config)
        _, document = parameters_for(self.config, 4, "platform")
        self.assertNotIn("stage4RoleAssignmentNaming", document["parameters"])
        self.config["parameters"]["platform"]["stage4RoleAssignmentNaming"] = "resource-id"
        validate_config(self.config, "test")
        for stage in range(4):
            self.assertEqual(stage_fingerprint(original, stage), stage_fingerprint(self.config, stage))
        self.assertNotEqual(stage_fingerprint(original, 4), stage_fingerprint(self.config, 4))
        _, early = parameters_for(self.config, 3, "platform")
        self.assertNotIn("stage4RoleAssignmentNaming", early["parameters"])
        self.config["parameters"]["platform"]["stage5Data"] = {"postgresqlDatabaseName": "litellm"}
        for mode in ("resource-id", "principal-id"):
            self.config["parameters"]["platform"]["stage4RoleAssignmentNaming"] = mode
            for stage in (4, 5):
                _, document = parameters_for(self.config, stage, "platform")
                self.assertEqual(document["parameters"]["stage4RoleAssignmentNaming"]["value"], mode)
        self.config["parameters"]["platform"]["stage4RoleAssignmentNaming"] = "skip-validation"
        with self.assertRaisesRegex(ValueError, "Invalid Stage 4 role assignment naming mode"):
            parameters_for(self.config, 4, "platform")

    def test_certificate_vault_parameters_are_stage4_only_and_preserve_early_fingerprints(self):
        self.config = certificate_config()
        previous = copy.deepcopy(self.config)
        previous["parameters"].pop("certificate-vault")
        validate_config(self.config, "test")
        for stage in range(4):
            self.assertEqual(stage_fingerprint(previous, stage), stage_fingerprint(self.config, stage))
        template, document = parameters_for(self.config, 4, "certificate-vault")
        self.assertEqual(template, ROOT / "infra/certificate-vault/main.bicep")
        values = {key: item["value"] for key, item in document["parameters"].items()}
        self.assertEqual(values["virtualNetworkName"], "target-vnet")
        self.assertEqual(values["privateEndpointSubnetName"], "snet-pe")
        self.assertEqual(values["logAnalyticsWorkspaceName"], "customer-logs")
        self.assertNotIn("workloadPrincipalId", values)
        for stage in (0, 3, 5):
            with self.assertRaisesRegex(ValueError, "does not belong"):
                parameters_for(self.config, stage, "certificate-vault")

    def test_supply_chain_gates_separate_source_from_private_target(self):
        self.assertIn("source_image_sbom_scan", stage_checks(3, self.config))
        self.assertNotIn("target_image_signature_sbom", stage_checks(3, self.config))
        self.assertIn("target_image_signature_sbom", stage_checks(4, self.config))
        old_checks = {
            3: ["oidc_scope", "image_signature_sbom", "target_isolation"],
            4: ["private_dns_egress", "private_runner", "workload_identity", "private_ingress"],
        }
        for stage, checks in old_checks.items():
            with self.subTest(stage=stage), self.assertRaisesRegex(ValueError, "incomplete"):
                validate_evidence([{**self.record, "stage": stage, "checks": checks}], stage, self.config, self.revision, self.now)

    def test_native_stage2_decision_does_not_require_future_images_or_proxy(self):
        original = copy.deepcopy(self.config)
        self.config["contentAudit"] = {"mode": "native", "retentionDays": 7, "contentPolicyAccepted": True}
        validate_config(self.config, "test")
        self.assertNotIn("application", self.config)
        self.assertNotIn("proxy", self.config)
        for stage in (0, 1):
            self.assertEqual(stage_fingerprint(original, stage), stage_fingerprint(self.config, stage))
        self.assertNotEqual(stage_fingerprint(original, 2), stage_fingerprint(self.config, 2))
        self.assertIn("content_audit_policy", stage_checks(2, self.config))
        self.assertIn("native_audit_access", stage_checks(8, self.config))
        self.assertNotIn("durable_audit_recovery", stage_checks(8, self.config))

    def test_cli_preflight_uses_environment_config_without_cloud_calls(self):
        environment = {"CUSTOMER_CONFIG_JSON": json.dumps(self.config), "MIGRATION_EVIDENCE_JSON": "[]", "MIGRATION_REVISION": self.revision, "AZURE_TENANT_ID": self.config["azure"]["tenantId"], "AZURE_SUBSCRIPTION_ID": self.config["azure"]["subscriptionId"]}
        with patch.dict("os.environ", environment, clear=True), patch("sys.argv", ["migration", "--stage", "0", "--mode", "preflight", "--environment", "test"]), patch("scripts.customer_migration.subprocess.run") as cloud:
            main()
            cloud.assert_not_called()
            with patch.dict("os.environ", {"AZURE_SUBSCRIPTION_ID": "different-scope"}):
                with self.assertRaisesRegex(MigrationError, "OIDC scope"):
                    main()

    def test_edge_preview_never_enables_traffic(self):
        _template, document = parameters_for(self.config, 9, "edge")
        self.assertFalse(document["parameters"]["enableApiTraffic"]["value"])
        self.assertFalse(document["parameters"]["enableAdminTraffic"]["value"])
        self.assertEqual(document["parameters"]["baseDomain"]["value"], self.config["baseDomain"])
        with self.assertRaises(ValueError):
            parameters_for(self.config, 8, "edge")

    def test_edge_requires_bounded_public_admin_source_cidrs(self):
        for value in ([], ["0.0.0.0/0"], ["10.50.0.0/24"], ["20.30.0.0/16"], ["20.30.40.50"]):
            invalid = copy.deepcopy(self.config)
            invalid["parameters"]["edge"]["adminAllowedCidrs"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                parameters_for(invalid, 9, "edge")

    def test_edge_rejects_origin_region_not_supported_by_front_door_private_link(self):
        self.config["parameters"]["edge"]["privateOrigin"]["privateLinkLocation"] = "westus"
        with self.assertRaisesRegex(ValueError, "Front Door Private Link location is unsupported"):
            parameters_for(self.config, 9, "edge")

    def test_future_admin_allowlist_placeholder_does_not_block_earlier_stages(self):
        self.config["parameters"]["edge"]["adminAllowedCidrs"] = ["REPLACE_ADMIN_ALLOWED_PUBLIC_CIDR"]
        validate_config(self.config, "test")
        parameters_for(self.config, 4, "platform")
        with self.assertRaises(ValueError):
            parameters_for(self.config, 9, "edge")

    def test_evidence_cannot_skip_stages(self):
        validate_evidence([self.record], 1, self.config, self.revision, self.now)
        with self.assertRaises(ValueError):
            validate_evidence([self.record], 2, self.config, self.revision, self.now)

    def test_single_operator_requires_explicit_policy_and_real_check_results(self):
        operator = self.record["approvedBy"][0]
        self.config["governance"] = {"approvalMode": "single-operator", "approverObjectIds": [operator], "singleOperatorRiskAccepted": True}
        validate_config(self.config, "test")
        record = {**self.record, "binding": "stage-config", "configSha256": stage_fingerprint(self.config, 0), "approvalMode": "single-operator", "approvedBy": [operator]}
        self.assertEqual(validate_evidence([record], 1, self.config, self.revision, self.now), {0})
        self.assertEqual(validate_evidence([{**record, "revision": "d" * 40}], 1, self.config, self.revision, self.now), {0})
        for updates in ({"approvedBy": [self.record["approvedBy"][1]]}, {"approvalMode": "dual"}, {"status": "pending"}, {"checks": []}):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                validate_evidence([{**record, **updates}], 1, self.config, self.revision, self.now)
        with self.assertRaisesRegex(ValueError, "configuration or revision mismatch"):
            validate_evidence([{**record, "revision": "invalid"}], 1, self.config, self.revision, self.now)
        self.config["governance"]["singleOperatorRiskAccepted"] = False
        with self.assertRaises(ValueError):
            validate_config(self.config, "test")

    def test_stage_binding_ignores_future_outputs_but_not_existing_scope(self):
        record = {**self.record, "binding": "stage-config", "configSha256": stage_fingerprint(self.config, 0)}
        self.config["parameters"]["edge"]["privateOrigin"]["privateLinkServiceId"] = "/resolved/pls"
        self.assertEqual(validate_evidence([record], 1, self.config, self.revision, self.now), {0})
        self.config["legacy"]["resourceGroup"] = "different-legacy"
        with self.assertRaises(ValueError):
            validate_evidence([record], 1, self.config, self.revision, self.now)

    def test_single_operator_is_not_described_as_dual_release(self):
        self.config["governance"] = {"approvalMode": "single-operator", "approverObjectIds": [self.record["approvedBy"][0]], "singleOperatorRiskAccepted": True}
        self.assertIn("single_operator_release", stage_checks(9, self.config))
        self.assertNotIn("dual_owner_release", stage_checks(9, self.config))

    def test_evidence_bound_to_config_revision_approvals_checks_and_date(self):
        for updates in ({"configSha256": "c" * 64}, {"revision": "d" * 40}, {"checks": []}, {"observedAt": "2026-08-01T00:00:00Z"}, {"observedAt": "2026-09-08T00:00:00Z"}, {"approvedBy": [self.record["approvedBy"][0]] * 2}, {"reportUrl": "https://evidence.customer.invalid/report?sig=private"}, {"status": "pending"}):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                validate_evidence([{**self.record, **updates}], 1, self.config, self.revision, self.now)

    def test_private_generated_parameters_and_no_workspace_escape(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "temp") as directory:
            _template, path = prepare(self.config, 1, "monitoring", Path(directory))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text())["parameters"]["aksClusterName"]["value"], "old-aks")
        with self.assertRaises(ValueError):
            prepare(self.config, 1, "monitoring", ROOT / "deploy")

    def test_what_if_routes_monitoring_to_legacy_and_refuses_destructive_changes(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "temp") as directory:
            template, path = prepare(self.config, 1, "monitoring", Path(directory))
            for kind in ("Delete", "Modify", "Unsupported", "Unknown", "Ignore"):
                with patch("scripts.customer_migration.subprocess.run") as command:
                    command.return_value.returncode = 0
                    command.return_value.stdout = json.dumps({"status": "Succeeded", "changes": [{"changeType": kind}]})
                    command.return_value.stderr = ""
                    with self.assertRaises(ValueError):
                        preview(self.config, template, path, "monitoring")
                    self.assertIn("rg-legacy", command.call_args.args[0])
                    self.assertNotIn("create", command.call_args.args[0])

    def test_workflow_requires_environment_and_never_applies_or_uploads_customer_data(self):
        workflow = yaml.load((ROOT / ".github/workflows/customer-migration.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(workflow["on"]["workflow_dispatch"]["inputs"]["stage"]["options"], [str(stage) for stage in range(10)])
        for job in workflow["jobs"].values():
            self.assertEqual(job["environment"], "${{ inputs.environment }}")
            for step in job["steps"]:
                if "uses" in step:
                    self.assertRegex(step["uses"], r"@[0-9a-f]{40}$")
                    self.assertNotIn("upload-artifact", step["uses"])
                command = step.get("run", "")
                self.assertNotIn("${{", command)
                self.assertNotIn("deployment group create", command)
                self.assertNotIn("kubectl apply", command)
                self.assertNotIn("az network dns", command)
        self.assertEqual(workflow["jobs"]["preview"]["needs"], "prepare")
        self.assertEqual(workflow["jobs"]["preview"]["if"], "inputs.mode == 'what-if'")