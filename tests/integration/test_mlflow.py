#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Integration tests for the mlflow relation (data-integrator requirer, MLflow provider).

These tests exercise the requirer side of the mlflow_client interface. Unlike most of the
data-integrator backends, MLflow is a Kubernetes charm, so this suite targets a Kubernetes
substrate (like the *-k8s backends) and requires the `mlflow-server` charm to expose the
`mlflow-client` relation (the provider side). They assert that, once related, the data-integrator
surfaces the MLflow username it requested (externally authenticated, hence password-less) and the
per-workspace grants it was given, and that editing the grants config takes effect without
recreating the relation.

The MLflow tracking server itself requires an Istio service mesh in ambient mode, an S3-compatible
object storage (Ceph, provided through s3-integrator) and a PostgreSQL database.
"""

import asyncio
import json
import logging
from pathlib import PosixPath

import pytest
from pytest_operator.plugin import OpsTest
from spark_test.core.s3 import Credentials

from .constants import (
    DATA_INTEGRATOR,
    MLFLOW,
    MLFLOW_ENTITY_NAME,
    MLFLOW_ENTITY_PERMISSIONS,
    MLFLOW_ENTITY_PERMISSIONS_UPDATED,
    MLFLOW_TIER,
    MLFLOW_TIER_UPDATED,
    MLFLOW_WORKSPACE_NAME,
    MLFLOW_WORKSPACE_NAME_UPDATED,
)
from .helpers import fetch_action_get_credentials
from .markers import only_on_k8s

logger = logging.getLogger(__name__)

ISTIO_BEACON_K8S = "istio-beacon-k8s"
ISTIO_K8S = "istio-k8s"
POSTGRESQL_K8S = "postgresql-k8s"
S3_INTEGRATOR = "s3-integrator"
S3_CREDENTIALS_SECRET = "s3-integrator-credentials"


async def deploy_istio_charm(ops_test: OpsTest, charm: str, *options: str) -> None:
    """Deploy an Istio charm and wait for it to be active.

    python-libjuju does not know the ubuntu@26.04 base of the Istio charms yet, so they are
    deployed through the CLI.
    """
    return_code, _, stderr = await ops_test.juju(
        "deploy", charm, "--channel=1.31/stable", "--trust", *options
    )
    assert return_code == 0, f"Failed to deploy {charm}: {stderr}"
    # tolerating the transient errors that the Istio charms may hit while the mesh comes up:
    await ops_test.model.wait_for_idle(
        apps=[charm], status="active", raise_on_error=False, timeout=1000
    )


@only_on_k8s
@pytest.mark.abort_on_fail
async def test_deploy(ops_test: OpsTest, data_integrator_charm: PosixPath, cloud_name: str):
    """Deploy the data-integrator and request an MLflow user with a per-workspace grant."""
    await ops_test.model.deploy(
        data_integrator_charm, application_name=DATA_INTEGRATOR, num_units=1
    )
    await ops_test.model.wait_for_idle(apps=[DATA_INTEGRATOR], idle_period=30)
    assert ops_test.model.applications[DATA_INTEGRATOR].status == "blocked"

    await ops_test.model.applications[DATA_INTEGRATOR].set_config({
        "entity-name": MLFLOW_ENTITY_NAME,
        "entity-permissions": MLFLOW_ENTITY_PERMISSIONS,
    })

    # without a relation the integrator stays blocked, asking to be related to the desired product:
    await ops_test.model.wait_for_idle(
        apps=[DATA_INTEGRATOR], raise_on_error=False, status="blocked", idle_period=60
    )
    assert ops_test.model.applications[DATA_INTEGRATOR].status == "blocked"


@only_on_k8s
@pytest.mark.abort_on_fail
async def test_deploy_service_mesh(ops_test: OpsTest, cloud_name: str):
    """Bring up the Istio ambient service mesh that the MLflow tracking server requires."""
    await deploy_istio_charm(ops_test, ISTIO_K8S)
    # only once Istio is up, as the beacon relies on it to put the whole model on the mesh,
    # behind a waypoint:
    await deploy_istio_charm(ops_test, ISTIO_BEACON_K8S, "--config", "model-on-mesh=true")


@only_on_k8s
@pytest.mark.abort_on_fail
async def test_deploy_and_relate_mlflow(
    ops_test: OpsTest, credentials: Credentials, cloud_name: str
):
    """Bring up the MLflow tracking server and relate the data-integrator to it."""
    # the identity of the model's waypoint, the only one the tracking server accepts in-mesh
    # traffic from:
    model_name = ops_test.model.name
    waypoint_principal = (
        f"cluster.local/ns/{model_name}/sa/{model_name}-{ISTIO_BEACON_K8S}-waypoint"
    )
    await asyncio.gather(
        ops_test.model.deploy(
            S3_INTEGRATOR, channel="2/stable", config={"endpoint": credentials.endpoint}
        ),
        ops_test.model.deploy(
            POSTGRESQL_K8S, channel="14/stable", config={"profile": "testing"}, trust=True
        ),
        ops_test.model.deploy(
            MLFLOW,
            channel="latest/edge",
            config={"istio_waypoint_principal": waypoint_principal},
            trust=True,
        ),
    )
    # s3-integrator takes the credentials for the Ceph object storage from a Juju secret:
    secret_uri = await ops_test.model.add_secret(
        name=S3_CREDENTIALS_SECRET,
        data_args=[
            f"access-key={credentials.access_key}",
            f"secret-key={credentials.secret_key}",
        ],
    )
    await ops_test.model.grant_secret(S3_CREDENTIALS_SECRET, S3_INTEGRATOR)
    await ops_test.model.applications[S3_INTEGRATOR].set_config({"credentials": secret_uri})
    await ops_test.model.wait_for_idle(
        apps=[S3_INTEGRATOR, POSTGRESQL_K8S], status="active", raise_on_blocked=False, timeout=1000
    )
    await ops_test.model.integrate(f"{ISTIO_BEACON_K8S}:service-mesh", f"{MLFLOW}:service-mesh")
    await ops_test.model.integrate(f"{S3_INTEGRATOR}:s3-credentials", f"{MLFLOW}:s3-credentials")
    await ops_test.model.integrate(POSTGRESQL_K8S, MLFLOW)
    # tolerating the transient errors that MLflow may hit while joining the mesh:
    await ops_test.model.wait_for_idle(
        apps=[MLFLOW], status="active", raise_on_error=False, timeout=1000
    )

    await ops_test.model.integrate(f"{DATA_INTEGRATOR}:mlflow", f"{MLFLOW}:mlflow-client")
    await ops_test.model.wait_for_idle(
        apps=[DATA_INTEGRATOR, MLFLOW], status="active", idle_period=30, timeout=1000
    )


@only_on_k8s
@pytest.mark.abort_on_fail
async def test_get_credentials(ops_test: OpsTest, cloud_name: str):
    """The integrator surfaces the provisioned MLflow username and per-workspace grants."""
    result = await fetch_action_get_credentials(
        ops_test.model.applications[DATA_INTEGRATOR].units[0]
    )

    assert result["ok"]
    credentials = result["mlflow"]
    assert credentials["username"] == MLFLOW_ENTITY_NAME
    assert json.loads(credentials["grants"]) == {MLFLOW_WORKSPACE_NAME: MLFLOW_TIER}


@only_on_k8s
@pytest.mark.abort_on_fail
async def test_edit_grants_without_recreating_relation(ops_test: OpsTest, cloud_name: str):
    """Editing the grants config is pushed to the live relation, without recreating it."""
    await ops_test.model.applications[DATA_INTEGRATOR].set_config({
        "entity-permissions": MLFLOW_ENTITY_PERMISSIONS_UPDATED,
    })
    await ops_test.model.wait_for_idle(
        apps=[DATA_INTEGRATOR, MLFLOW], status="active", idle_period=30, timeout=1000
    )

    result = await fetch_action_get_credentials(
        ops_test.model.applications[DATA_INTEGRATOR].units[0]
    )
    credentials = result["mlflow"]
    assert credentials["username"] == MLFLOW_ENTITY_NAME
    assert json.loads(credentials["grants"]) == {
        MLFLOW_WORKSPACE_NAME_UPDATED: MLFLOW_TIER_UPDATED
    }
