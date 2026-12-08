from src.domain.ai_models.autonomous_agent import AutonomousInventoryAgent

def test_autonomous_inventory_agent_instantiation():
    """Test that AutonomousInventoryAgent can be instantiated."""
    agent = AutonomousInventoryAgent()
    assert agent is not None

def test_evaluate_stockout_risks():
    """Test evaluate_stockout_risks method."""
    agent = AutonomousInventoryAgent()
    assert agent.evaluate_stockout_risks() == []
    actions = agent.evaluate_stockout_risks([{"sku": "SKU-1", "stock": 2, "minStock": 10}])
    assert len(actions) == 1
    assert actions[0]["sku"] == "SKU-1"
    assert actions[0]["quantity"] == 18
