# SPDX-License-Identifier: LGPL-2.1-or-later
#
# Copyright (C) 2023 Collabora Limited
# Author: Guillaume Tucker <guillaume.tucker@collabora.com>
# Author: Jeny Sadadia <jeny.sadadia@collabora.com>

"""Unit tests for KernelCI API bindings"""

from unittest.mock import Mock

import kernelci.api
import kernelci.api.helper
import kernelci.api.latest
import kernelci.config

from .conftest import APIHelperTestData


def test_api_init(get_api_config):
    """Test that all the API configurations can be initialised (offline)"""
    for api_name, api_config in get_api_config.items():
        print(f"API config name: {api_name}")
        api = kernelci.api.get_api(api_config)
        assert isinstance(api, kernelci.api.API)
        helper = kernelci.api.helper.APIHelper(api)
        assert isinstance(helper, kernelci.api.helper.APIHelper)


def test_subscribe_without_filter(get_api_config, mock_api_subscribe):
    """Test method used to subscribe the `node` channel without any filters"""
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        sub_id = helper.subscribe_filters()
        assert isinstance(sub_id, int)


def test_subscribe_with_filter(get_api_config, mock_api_subscribe):
    """Test method used to subscribe the `test` channel with filter"""
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        sub_id = helper.subscribe_filters(
            filters={"name": "checkout"}, channel="test"
        )
        assert isinstance(sub_id, int)


def test_subscribe_with_subscriber_id(get_api_config, monkeypatch):
    """Test durable subscription ID forwarding through APIHelper"""
    mock_subscribe = Mock(return_value=1)
    monkeypatch.setattr(
        kernelci.api.latest.LatestAPI, "subscribe", mock_subscribe
    )
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        sub_id = helper.subscribe_filters(
            channel="node", subscriber_id="scheduler:node"
        )
        assert isinstance(sub_id, int)
        mock_subscribe.assert_called_with("node", False, "scheduler:node")


def test_api_subscribe_sends_subscriber_id(get_api_config, monkeypatch):
    """Test durable subscription ID query param in the API binding"""
    response = Mock()
    response.json.return_value = {"id": 1}
    mock_post = Mock(return_value=response)
    monkeypatch.setattr(kernelci.api.API, "_post", mock_post)

    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        sub_id = api.subscribe(
            "node", promisc=True, subscriber_id="scheduler:node"
        )
        assert sub_id == 1
        mock_post.assert_called_with(
            "subscribe/node",
            params={"promisc": True, "subscriber_id": "scheduler:node"},
        )
        break


def test_unsubscribe(get_api_config, mock_api_unsubscribe):
    "Test method used to unsubscribe"
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        helper.unsubscribe_filters(sub_id=1)


def test_get_node_from_event(get_api_config, mock_api_get_node_from_id):
    "Test method to get node from event data"
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        node = helper.get_node_from_event(
            APIHelperTestData().get_test_cloud_event()["data"]
        )
        assert node.keys() == {
            "id",
            "artifacts",
            "created",
            "data",
            "group",
            "holdoff",
            "kind",
            "name",
            "path",
            "parent",
            "result",
            "state",
            "timeout",
            "updated",
        }


def test_submit_regression(get_api_config, mock_api_post_regression):
    """Test method to submit regression object to API"""
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        resp = helper.submit_regression(
            regression=APIHelperTestData().regression_node
        )
        assert resp.status_code == 200
        assert resp.json().keys() == {
            "id",
            "artifacts",
            "created",
            "data",
            "group",
            "holdoff",
            "kind",
            "name",
            "path",
            "parent",
            "result",
            "state",
            "timeout",
            "updated",
        }


def test_pubsub_event_filter_positive(get_api_config, mock_api_subscribe):
    """Test PubSub event filter
    This is a positive test where pubsub event matches provided
    subscription filter. Hence, `helper.pubsub_event_filter` is
    expected to return `True`."""
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        sub_id = helper.subscribe_filters(
            filters={"op": "created"},
        )

        event_data = {
            "op": "created",
            "id": "6332d8f51a45d41c279e7a01",
        }
        ret = helper.pubsub_event_filter(sub_id=sub_id, event=event_data)
        assert ret is True


def test_pubsub_event_filter_negative(get_api_config, mock_api_subscribe):
    """Test PubSub event filter
    This is a negative test where pubsub event does not matche provided
    subscription filter. Hence, `helper.pubsub_event_filter` is
    expected to return `False`."""
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        sub_id = helper.subscribe_filters(
            filters={"op": "created"},
        )

        event_data = {
            "op": "updated",
            "id": "6332d8f51a45d41c279e7a01",
        }
        ret = helper.pubsub_event_filter(sub_id=sub_id, event=event_data)
        assert ret is False


def test_submit_results(
    get_api_config, mock_api_put_nodes, mock_api_get_node_from_id
):
    """Test method to submit a hierarchy of results"""
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        results = {
            "node": APIHelperTestData().kunit_node,
            "child_nodes": [
                {
                    "node": APIHelperTestData().kunit_child_node,
                    "child_nodes": [],
                }
            ],
        }
        resp = helper.submit_results(
            results=results,
            root=APIHelperTestData().kunit_node,
        )
        assert len(resp) == 2
        assert resp[1].keys() == {
            "id",
            "artifacts",
            "created",
            "data",
            "group",
            "holdoff",
            "kind",
            "name",
            "path",
            "parent",
            "result",
            "state",
            "timeout",
            "updated",
        }


def test_submit_results_keeps_commit_message_only_on_root():
    api = Mock()
    data = APIHelperTestData()
    root = data.kunit_node
    revision = root["data"]["kernel_revision"].copy()
    root["data"]["kernel_revision"]["commit_message"] = "Merge branch 'test'"
    api.node.get.side_effect = [root, data.checkout_node]

    case = {
        "node": {"name": "case", "result": "pass", "data": root["data"]},
        "child_nodes": [],
    }
    suite = {"node": data.kunit_child_node, "child_nodes": [case]}
    results = {
        "node": {"result": "pass", "artifacts": {}},
        "child_nodes": [suite],
    }
    kernelci.api.helper.APIHelper(api).submit_results(results, root)

    payload = api._put.call_args.args[1]
    assert payload["node"]["data"]["kernel_revision"] == {
        **revision,
        "commit_message": "Merge branch 'test'",
    }
    suite = payload["child_nodes"][0]
    case = suite["child_nodes"][0]
    for child in (suite, case):
        assert child["node"]["data"]["kernel_revision"] == revision
    api.node.find.assert_not_called()


def test_get_commit_message_from_checkout():
    api = Mock()
    helper = kernelci.api.helper.APIHelper(api)
    data = APIHelperTestData()
    node = data.kunit_node
    node["treeid"] = "tree-id"
    revision = node["data"]["kernel_revision"]
    revision["commit_message"] = None
    checkout = data.checkout_node
    checkout["treeid"] = node["treeid"]
    checkout["data"]["kernel_revision"]["commit_message"] = "Fix driver"
    api.node.find.return_value = [checkout]

    assert helper.get_commit_message(node) == "Fix driver"
    api.node.find.assert_called_once_with(
        {
            "kind": "checkout",
            "treeid": node["treeid"],
            "data.kernel_revision.commit": revision["commit"],
        },
        limit=1,
    )
    api.node.find.return_value = []
    assert helper.get_commit_message(node) is None


def test_get_commit_message_without_lookup():
    api = Mock()
    helper = kernelci.api.helper.APIHelper(api)
    node = APIHelperTestData().kunit_node
    assert helper.get_commit_message(node) is None
    node["treeid"] = "tree-id"
    assert helper.get_commit_message({**node, "kind": "checkout"}) is None
    assert helper.get_commit_message({**node, "data": {}}) is None
    node["data"]["kernel_revision"]["commit_message"] = "Fix driver"
    assert helper.get_commit_message(node) == "Fix driver"
    api.node.find.assert_not_called()


def test_receive_event_node(
    get_api_config,
    mock_receive_event,
    mock_api_get_node_from_id,
    mock_api_subscribe,
):
    """Test method to receive node from event"""
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        sub_id = helper.subscribe_filters(
            filters={"op": "created"},
        )
        resp, _ = helper.receive_event_node(sub_id=sub_id)
        assert resp.keys() == {
            "id",
            "artifacts",
            "created",
            "data",
            "group",
            "holdoff",
            "kind",
            "name",
            "path",
            "parent",
            "result",
            "state",
            "timeout",
            "updated",
        }


def test_prepare_results(get_api_config, mock_api_get_node_from_id):
    """Test method to prepare hierarchy of test results"""
    for _, api_config in get_api_config.items():
        api = kernelci.api.get_api(api_config)
        helper = kernelci.api.helper.APIHelper(api)
        root = APIHelperTestData().kunit_node
        child_node = APIHelperTestData().kunit_child_node
        results = {
            "node": root,
            "child_nodes": [{"node": child_node, "child_nodes": []}],
        }
        base = {
            "data": {"kernel_revision": root["data"]["kernel_revision"]},
            "group": root["name"],
            "state": "done",
        }
        parent = api.node.get(root["parent"])
        resp = helper._prepare_results(results, parent, base)
        assert resp["node"] == root
        assert set(resp["child_nodes"][0]["node"]) == {
            "artifacts",
            "data",
            "group",
            "kind",
            "name",
            "parent",
            "path",
            "result",
            "state",
        }
