"""Explicit main creation for tests of already-started normal conversations."""
from test_s1_gui import wait


def ensure_mains(qapp, controller):
    if controller.state != "idle" or controller.snapshot.conversations:
        return
    for cid, _name, _persona in controller.characters:
        assert controller.select_character(cid)
        wait(qapp, lambda: controller.state == "idle" and not controller.conversation_busy)
        assert controller.create_main()
        wait(qapp, lambda: controller.state == "idle" and not controller.conversation_busy)
    first = controller.snapshot.conversations[0].id
    assert controller.switch(first)
    wait(qapp, lambda: controller.state == "idle" and controller.snapshot.selected == first)
