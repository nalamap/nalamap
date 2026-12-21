import logging
from typing import Any, Dict, List

from fastapi import APIRouter
from langchain_core.messages import HumanMessage, ToolMessage
from pydantic import BaseModel

from models.geodata import GeoDataObject
from models.states import GeoDataAgentState
from services.single_agent import create_geo_agent

logger = logging.getLogger(__name__)

router = APIRouter()


class AutoStyleRequest(BaseModel):
    layers: List[Dict[str, Any]]


class AutoStyleResponse(BaseModel):
    success: bool
    message: str
    styled_layers: List[Dict[str, Any]]


def _needs_styling(layer: GeoDataObject) -> bool:
    """A layer without a style, or with the default colours, still needs styling."""
    style = getattr(layer, "style", None)
    return style is None or (
        style.stroke_color in ["#3388f", None] and style.fill_color in ["#3388f", None]
    )


@router.post("/auto-style", response_model=AutoStyleResponse)
async def auto_style_layers(request: AutoStyleRequest):
    """
    Apply automatic AI-powered styling to uploaded layers based on their names.
    """
    try:
        if not request.layers:
            return AutoStyleResponse(
                success=True,
                message="No layers provided for styling",
                styled_layers=[],
            )

        # Convert dict layers to GeoDataObject instances
        geodata_layers = []
        for layer_dict in request.layers:
            try:
                # Create GeoDataObject from the layer dict
                layer = GeoDataObject(**layer_dict)
                geodata_layers.append(layer)
            except Exception:
                logger.warning("Could not convert layer to GeoDataObject")
                continue

        if not geodata_layers:
            return AutoStyleResponse(
                success=False,
                message="No valid layers found for styling",
                styled_layers=[],
            )

        # Check if any layers need automatic styling (have default colors or no style)
        layers_needing_styling = [layer for layer in geodata_layers if _needs_styling(layer)]

        if not layers_needing_styling:
            # Convert back to dicts
            styled_layer_dicts = [
                layer.dict() if hasattr(layer, "dict") else layer.__dict__
                for layer in geodata_layers
            ]
            return AutoStyleResponse(
                success=True,
                message="No layers need automatic styling - all already have custom styling",
                styled_layers=styled_layer_dicts,
            )

        # Create a message that triggers automatic styling
        styling_prompt = (
            f"I've detected {len(layers_needing_styling)} newly uploaded "
            f"layer(s) that need automatic styling. "
            "Please check for layers needing styling using "
            "check_and_auto_style_layers, then analyze the layer names using "
            "auto_style_new_layers, and finally apply intelligent "
            "AI-powered styling to these layers using style_map_layers with "
            "appropriate cartographic colors."
        )

        # Create state for the agent
        state = GeoDataAgentState(
            messages=[HumanMessage(content=styling_prompt)],
            geodata_last_results=[],
            geodata_layers=geodata_layers,
            results_title="",
            geodata_results=[],
        )

        # create single agent
        single_agent, _llm = await create_geo_agent()

        # Invoke the single agent to apply automatic styling
        result = single_agent.invoke(state, debug=False)

        # Get the updated layers with applied styling
        updated_layers = result.get("geodata_layers", geodata_layers)

        # Tool exceptions reach the agent as error results instead of raising (#346). A run
        # with a failed tool call counts only if every layer that needed styling got styled,
        # for example because the model retried the call.
        failures = [
            m
            for m in result.get("messages", [])
            if isinstance(m, ToolMessage) and m.status == "error"
        ]
        if failures:
            # Layers are keyed by id and data source, as the state reducer keys them.
            styled = {
                (layer.id, layer.data_source_id)
                for layer in updated_layers
                if not _needs_styling(layer)
            }
            unstyled = [
                layer
                for layer in layers_needing_styling
                if (layer.id, layer.data_source_id) not in styled
            ]
            if unstyled:
                logger.warning(
                    "Automatic styling left %d layer(s) unstyled after a failed tool call: %s",
                    len(unstyled),
                    failures[-1].content[:200],
                )
                return AutoStyleResponse(
                    success=False,
                    message="Error applying automatic styling",
                    styled_layers=request.layers,
                )

        # Convert back to dicts for the response
        styled_layer_dicts = []
        for layer in updated_layers:
            if hasattr(layer, "dict"):
                styled_layer_dicts.append(layer.dict())
            else:
                styled_layer_dicts.append(layer.__dict__)

        logger.info(
            f"Successfully applied automatic styling to " f"{len(layers_needing_styling)} layers"
        )

        return AutoStyleResponse(
            success=True,
            message=(
                f"Successfully applied automatic AI styling to "
                f"{len(layers_needing_styling)} layer(s)"
            ),
            styled_layers=styled_layer_dicts,
        )

    except Exception:
        logger.error("Error in auto_style_layers")
        return AutoStyleResponse(
            success=False,
            message="Error applying automatic styling",
            styled_layers=request.layers,  # Return original layers on error
        )
