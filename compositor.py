import logging
from pywayland.server import Display
from xkbcommon import xkb
from wlroots import xwayland
from wlroots.allocator import Allocator
from wlroots.backend import Backend
from wlroots.renderer import Renderer
from wlroots.util.log import log_init
from wlroots.wlr_types import (
    Cursor,
    DataDeviceManager,
    OutputLayout,
    Scene,
    Seat,
    XCursorManager,
    XdgShell,
)
from wlroots.wlr_types.keyboard import Keyboard
from wlroots.wlr_types.pointer import PointerAxisEvent, PointerButtonEvent, PointerMotionEvent

# Set up wlroots logging
log_init(logging.DEBUG)

class View:
    """Wrapper for a floating application window."""
    def __init__(self, xdg_toplevel, compositor):
        self.xdg_toplevel = xdg_toplevel
        self.compositor = compositor
        self.mapped = False
        
        # Add the window to our scene graph so it gets rendered
        self.scene_tree = Scene.xdg_surface_create(
            self.compositor.scene.tree, xdg_toplevel.base
        )
        self.scene_node = self.scene_tree.node

        # Listeners for window lifecycle
        self.xdg_toplevel.base.map_event.add(self.on_map)
        self.xdg_toplevel.base.unmap_event.add(self.on_unmap)
        self.xdg_toplevel.base.destroy_event.add(self.on_destroy)

    def on_map(self, _):
        self.mapped = True
        # Center the window on the screen for the prototype
        self.scene_node.set_position(100, 100) 
        self.compositor.views.append(self)
        self.focus()

    def on_unmap(self, _):
        self.mapped = False
        if self in self.compositor.views:
            self.compositor.views.remove(self)

    def on_destroy(self, _):
        self.on_unmap(None)

    def focus(self):
        # Bring window to front of the scene graph
        self.scene_node.raise_to_top()
        
        # Tell the keyboard this window has focus
        keyboard = self.compositor.seat.get_keyboard()
        if keyboard:
            self.compositor.seat.keyboard_notify_enter(
                self.xdg_toplevel.base.surface, keyboard.keycodes, keyboard.modifiers
            )


class MyCompositor:
    def __init__(self):
        # 1. Core Setup
        self.display = Display()
        self.backend = Backend.autocreate(self.display)
        self.renderer = Renderer.autocreate(self.backend)
        self.renderer.init_display(self.display)
        self.allocator = Allocator.autocreate(self.backend, self.renderer)
        
        # 2. Scene Graph & Output Management
        self.scene = Scene(self.display)
        self.output_layout = OutputLayout()
        self.scene.attach_output_layout(self.output_layout)
        
        self.backend.new_output_event.add(self.on_new_output)
        self.outputs = []
        self.views = []

        # 3. Input Handling (The Seat)
        self.seat = Seat(self.display, "seat0")
        self.backend.new_input_event.add(self.on_new_input)
        
        # 4. Cursor Setup
        self.cursor = Cursor(self.output_layout)
        self.cursor_manager = XCursorManager(24) # Standard cursor size
        self.cursor_manager.load(1.0)
        
        self.cursor.motion_event.add(self.on_cursor_motion)
        self.cursor.button_event.add(self.on_cursor_button)

        # Interactive Movement State Machine
        self.cursor_mode = "passthrough"
        self.grabbed_view = None
        self.grab_x = 0.0
        self.grab_y = 0.0

        # 5. Shell Setup (Application Windows)
        self.xdg_shell = XdgShell(self.display, 3)
        self.xdg_shell.new_surface_event.add(self.on_new_xdg_surface)

    def on_new_output(self, output):
        output.init_render(self.allocator, self.renderer)
        output.set_mode(output.preferred_mode())
        output.enable()
        output.commit()
        
        self.output_layout.add_auto(output)
        output.frame_event.add(self.on_frame)
        self.outputs.append(output)

    def on_frame(self, output):
        # The Scene graph handles clearing the screen and rendering all windows!
        self.scene.output_commit(output)
        output.render_software_cursors(None) # Draw the mouse pointer

    def on_new_xdg_surface(self, surface):
        if surface.role == surface.Role.TOPLEVEL:
            # Wrap the raw surface in our View class
            View(surface.toplevel, self)

    def on_new_input(self, device):
        if device.device_type == device.DeviceType.POINTER:
            self.cursor.attach_input_device(device)
        elif device.device_type == device.DeviceType.KEYBOARD:
            keyboard = Keyboard(device)
            # Set standard US keymap
            keymap = xkb.Keymap.create_from_names(xkb.Context(), rules="evdev", model="pc105", layout="us")
            keyboard.set_keymap(keymap)
            self.seat.set_keyboard(device)

    def on_cursor_motion(self, event: PointerMotionEvent):
        # Update hardware cursor
        self.cursor.move(event.device, event.delta_x, event.delta_y)
        self.process_cursor_motion(event.time_msec)

    def process_cursor_motion(self, time_msec):
        # Determine what window is currently under the mouse
        node, surface_x, surface_y = self.scene.tree.node.at(self.cursor.x, self.cursor.y)
        
        if self.cursor_mode == "move" and self.grabbed_view:
            # Drag logic: Calculate delta and apply to window position
            dx = self.cursor.x - self.grab_x
            dy = self.cursor.y - self.grab_y
            self.grabbed_view.scene_node.set_position(
                int(self.grab_view_x + dx), 
                int(self.grab_view_y + dy)
            )
        elif node and node.type == node.NodeType.BUFFER:
            # Hover logic: Change cursor icon and notify app
            self.cursor_manager.set_cursor_image("left_ptr", self.cursor)
            surface = node.buffer.surface
            self.seat.pointer_notify_enter(surface, surface_x, surface_y)
            self.seat.pointer_notify_motion(time_msec, surface_x, surface_y)
        else:
            # Hovering over empty desktop
            self.cursor_manager.set_cursor_image("left_ptr", self.cursor)
            self.seat.pointer_clear_focus()

    def on_cursor_button(self, event: PointerButtonEvent):
        # Tell the app a click happened
        self.seat.pointer_notify_button(event.time_msec, event.button, event.state)

        if event.state == event.state.PRESSED:
            # Hit testing: Did we click a window?
            node, _, _ = self.scene.tree.node.at(self.cursor.x, self.cursor.y)
            if node and node.type == node.NodeType.BUFFER:
                # Find the View object associated with this surface
                for view in self.views:
                    if view.scene_node == node.parent:
                        self.grabbed_view = view
                        view.focus()
                        
                        # Start dragging!
                        self.cursor_mode = "move"
                        self.grab_x = self.cursor.x
                        self.grab_y = self.cursor.y
                        self.grab_view_x = view.scene_node.x
                        self.grab_view_y = view.scene_node.y
                        break

        elif event.state == event.state.RELEASED:
            # Drop the window
            self.cursor_mode = "passthrough"
            self.grabbed_view = None

    def run(self):
        socket = self.display.add_socket()
        print(f"Wayland Compositor running on: {socket.decode()}")
        self.backend.start()
        self.display.run()

if __name__ == "__main__":
    compositor = MyCompositor()
    try:
        compositor.run()
    except KeyboardInterrupt:
        print("Shutting down compositor...")
        compositor.display.terminate()