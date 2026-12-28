import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage

from api import auto_styling


@pytest.fixture
def auto_styling_client():
    app = FastAPI()
    app.include_router(auto_styling.router)
    return TestClient(app)


def make_layer_payload(**overrides):
    payload = {
        "id": "layer-1",
        "data_source_id": "source-1",
        "data_type": "GeoJson",
        "data_origin": "uploaded",
        "data_source": "Test Source",
        "data_link": "http://example.com/data.geojson",
        "name": "Rivers of Africa",
        "title": "Rivers of Africa",
        "description": "Major rivers dataset",
        "layer_type": "GeoJSON",
        "visible": True,
        "style": {
            "stroke_color": "#3388f",
            "fill_color": "#3388f",
            "stroke_weight": 2,
            "fill_opacity": 0.3,
        },
    }
    payload.update(overrides)
    return payload


def test_auto_style_layers_returns_message_when_no_layers(auto_styling_client):
    response = auto_styling_client.post("/auto-style", json={"layers": []})
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["message"] == "No layers provided for styling"
    assert data["styled_layers"] == []


def test_auto_style_layers_returns_error_for_invalid_input(auto_styling_client):
    response = auto_styling_client.post("/auto-style", json={"layers": [{"foo": "bar"}]})
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert data["message"] == "No valid layers found for styling"
    assert data["styled_layers"] == []


def test_auto_style_layers_invokes_agent_and_returns_updated_layers(
    auto_styling_client, monkeypatch
):
    updated_colors = {"stroke_color": "#123456", "fill_color": "#654321"}

    class DummyAgent:
        def __init__(self):
            self.invocations = []

        def invoke(self, state, debug=False):
            self.invocations.append((state, debug))
            # mutate first layer style to simulate agent styling
            styled_layer = state["geodata_layers"][0]
            styled_layer.style.stroke_color = updated_colors["stroke_color"]
            styled_layer.style.fill_color = updated_colors["fill_color"]
            return {"geodata_layers": state["geodata_layers"]}

    dummy_agent = DummyAgent()

    async def _fake_create():
        return dummy_agent, None

    monkeypatch.setattr(auto_styling, "create_geo_agent", _fake_create)

    payload = {"layers": [make_layer_payload()]}
    response = auto_styling_client.post("/auto-style", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["message"] == "Successfully applied automatic AI styling to 1 layer(s)"
    assert len(data["styled_layers"]) == 1
    styled_layer = data["styled_layers"][0]
    assert styled_layer["style"]["stroke_color"] == updated_colors["stroke_color"]
    assert styled_layer["style"]["fill_color"] == updated_colors["fill_color"]
    assert dummy_agent.invocations, "Agent was not invoked"


def test_auto_style_layers_returns_original_for_pre_styled_layer(auto_styling_client, monkeypatch):
    class DummyAgent:
        def invoke(self, state, debug=False):
            raise AssertionError("Agent should not be invoked for pre-styled layers")

    async def _fake_create():
        return DummyAgent(), None

    monkeypatch.setattr(auto_styling, "create_geo_agent", _fake_create)

    custom_style = {
        "stroke_color": "#000000",
        "fill_color": "#ff9900",
        "stroke_weight": 2,
        "fill_opacity": 0.5,
    }
    layer_payload = make_layer_payload(style=custom_style)

    response = auto_styling_client.post("/auto-style", json={"layers": [layer_payload]})
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["message"] == "No layers need automatic styling - all already have custom styling"
    returned_style = data["styled_layers"][0]["style"]
    for key, value in custom_style.items():
        assert returned_style[key] == value


def restyled(layers, ids):
    """New layer objects with custom colours for `ids`, as style_map_layers returns them."""
    out = []
    for layer in layers:
        data = layer.model_dump()
        if layer.id in ids:
            data["style"].update(stroke_color="#123456", fill_color="#654321")
        out.append(type(layer)(**data))
    return out


@pytest.mark.parametrize(
    "after_failure, styled_ids, success",
    [
        pytest.param([], set(), False, id="nothing-after"),
        pytest.param(["Layer info"], set(), False, id="inspection-only"),
        pytest.param(["Styled 1 layer"], {"layer-2"}, False, id="other-layer-styled"),
        pytest.param(["Styled 2 layers"], {"layer-1", "layer-2"}, True, id="retry-styled-all"),
    ],
)
def test_auto_style_layers_reports_a_failed_tool_call(
    auto_styling_client, monkeypatch, after_failure, styled_ids, success
):
    """#346: a tool exception now reaches the agent as an error result, not an exception.
    The run still fails unless every layer that needed styling ends up styled."""
    failed = ToolMessage(content="Error: style_map_layers failed", tool_call_id="1", status="error")
    later = [ToolMessage(content=c, tool_call_id=str(i + 2)) for i, c in enumerate(after_failure)]

    class DummyAgent:
        def invoke(self, state, debug=False):
            layers = restyled(state["geodata_layers"], styled_ids)
            return {"geodata_layers": layers, "messages": [failed, *later]}

    async def _fake_create():
        return DummyAgent(), None

    monkeypatch.setattr(auto_styling, "create_geo_agent", _fake_create)
    layers = [make_layer_payload(), make_layer_payload(id="layer-2", name="Lakes")]
    response = auto_styling_client.post("/auto-style", json={"layers": layers})

    data = response.json()
    assert data["success"] is success
    if success:
        assert all(item["style"]["fill_color"] == "#654321" for item in data["styled_layers"])
    else:
        assert data["message"] == "Error applying automatic styling"
        assert [item["style"] for item in data["styled_layers"]] == [
            item["style"] for item in layers
        ]


def test_auto_style_layers_tells_same_id_layers_apart_by_data_source(
    auto_styling_client, monkeypatch
):
    """Layers are keyed by id and data source, so styling one of two layers that share an
    id doesn't count for the other."""
    failed = ToolMessage(content="Error: style_map_layers failed", tool_call_id="1", status="error")

    class DummyAgent:
        def invoke(self, state, debug=False):
            layers = []
            for layer in state["geodata_layers"]:
                data = layer.model_dump()
                if layer.data_source_id == "source-2":
                    data["style"].update(stroke_color="#123456", fill_color="#654321")
                layers.append(type(layer)(**data))
            return {"geodata_layers": layers, "messages": [failed]}

    async def _fake_create():
        return DummyAgent(), None

    monkeypatch.setattr(auto_styling, "create_geo_agent", _fake_create)
    layers = [make_layer_payload(), make_layer_payload(data_source_id="source-2")]
    data = auto_styling_client.post("/auto-style", json={"layers": layers}).json()

    assert data["success"] is False
