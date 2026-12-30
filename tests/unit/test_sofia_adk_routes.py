from google.adk.flows.llm_flows.agent_transfer import _get_transfer_targets
from src.services.adk.agents.llm_agent_builder import _assemble_llm_agent


def agent(name, *children):
    return _assemble_llm_agent({"name": name, "model": "test"}, list(children))


def targets(node):
    return {item.name for item in _get_transfer_targets(node)}


def test_route_changes_without_crossing_unrelated_branches():
    close = agent("subagent_fechamento_crcn")
    booking = agent("subagent_posvenda_booking_crcn")
    sales = agent("subagent_reservas_crcn", close)
    support = agent("subagent_posvenda_crcn", booking)
    root = agent("sofia_orquestradora_crcn", sales, support)
    assert targets(root) == {sales.name, support.name}
    assert targets(support) == {booking.name, sales.name, root.name}
    assert targets(sales) == {close.name, support.name, root.name}
    assert targets(close) == {sales.name}
    assert targets(booking) == {support.name}
    assert close.root_agent is root and booking.root_agent is root
    assert root.find_agent(close.name) is close


def test_unrelated_agents_keep_existing_transfer_scope():
    child = agent("unrelated")
    parent = agent("other", child)
    assert targets(parent) == {child.name}
    assert not targets(child)
