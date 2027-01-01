// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const IFACE = `<node><interface name="org.aetherion.ComputerUse">
  <method name="WindowRequest">
    <arg type="s" direction="in"/><arg type="s" direction="in"/>
    <arg type="s" direction="in"/><arg type="s" direction="out"/>
  </method>
  <method name="ClipboardText">
    <arg type="s" direction="in"/><arg type="s" direction="in"/>
    <arg type="s" direction="out"/>
  </method>
</interface></node>`;

export class WindowBridge {
    constructor() {
        this.epoch = GLib.uuid_string_random();
        this.secret = Gio.File.new_for_path(GLib.build_filenamev([
            GLib.get_user_runtime_dir(), 'aetherion-window-bridge.key',
        ]));
        this.exported = Gio.DBusExportedObject.wrapJSObject(IFACE, this);
        this.exported.export(Gio.DBus.session, '/org/aetherion/ComputerUse');
    }

    destroy() {
        if (this._motionSignal)
            this._tracker.disconnect(this._motionSignal);
        this.exported.unexport();
    }

    authorize(token) {
        const [, bytes] = this.secret.load_contents(null);
        if (!/^[0-9a-f]{64}$/.test(token) || token !== new TextDecoder().decode(bytes))
            throw new Error('Unauthorized Aetherion window request');
        if (Main.sessionMode.isLocked || Main.sessionMode.isGreeter || Main.modalCount ||
            Main.overview.visible)
            throw new Error('Desktop is locked or a shell overlay is active');
    }

    ClipboardTextAsync([token, expected], invocation) {
        try {
            this.authorize(token);
            if (`${this.epoch}:${global.display.get_focus_window()?.get_id()}` !== expected)
                throw new Error('The clipboard source window lost focus');
            St.Clipboard.get_default().get_text(St.ClipboardType.CLIPBOARD, (_clipboard, text) => {
                if (`${this.epoch}:${global.display.get_focus_window()?.get_id()}` !== expected) {
                    invocation.return_dbus_error('org.aetherion.Error.Focus', 'Clipboard source lost focus');
                    return;
                }
                invocation.return_value(new GLib.Variant('(s)', [text ?? '']));
            });
        } catch (e) {
            invocation.return_dbus_error('org.aetherion.Error.Clipboard', e.message);
        }
    }

    WindowRequest(token, operation, id) {
        this.authorize(token);

        if (operation === 'pointer') {
            const [x, y] = global.get_pointer();
            if (this._motionSerial === undefined) {
                this._motionSerial = 0;
                this._tracker = global.backend?.get_cursor_tracker?.();
                let lastX = x, lastY = y;
                if (this._tracker)
                    this._motionSignal = this._tracker.connect('position-invalidated', () => {
                        const [px, py] = global.get_pointer();
                        if (px !== lastX || py !== lastY) {
                            this._motionSerial++;
                            lastX = px;
                            lastY = py;
                        }
                    });
            }
            return JSON.stringify([x, y, this._motionSerial]);
        }
        const all = global.get_window_actors().map(actor => actor.meta_window).filter(Boolean);
        const windows = all.filter(w => !w.is_override_redirect() && [
            Meta.WindowType.NORMAL, Meta.WindowType.DIALOG,
            Meta.WindowType.MODAL_DIALOG, Meta.WindowType.UTILITY,
        ].includes(w.get_window_type()));
        const idOf = w => `${this.epoch}:${w.get_id()}`;
        const stack = global.display.sort_windows_by_stacking(all);
        const visible = w => !w.minimized && !w.is_hidden() && w.showing_on_its_workspace();
        const owned = (candidate, root) => {
            for (let w = candidate.get_transient_for(), depth = 0; w && depth < 16;
                w = w.get_transient_for(), depth++) {
                if (w === root)
                    return true;
            }
            return false;
        };
        const rect = w => {
            const r = w.get_frame_rect();
            return [r.x, r.y, r.width, r.height];
        };
        const family = w => stack.filter(other => other !== w && visible(other) && owned(other, w));
        const describe = w => {
            const r = w.get_frame_rect();
            const popups = family(w);
            const surfaces = [w, ...popups];
            const focus = global.display.get_focus_window();
            const covering = stack.filter(other => {
                if (!visible(other) || surfaces.includes(other))
                    return false;
                const [ox, oy, ow, oh] = rect(other);
                return surfaces.some(s => {
                    const [x, y, width, height] = rect(s);
                    return stack.indexOf(other) > stack.indexOf(s) &&
                        ox < x + width && ox + ow > x && oy < y + height && oy + oh > y;
                });
            });
            return {
                id: idOf(w), title: w.get_title() ?? '', app: w.get_wm_class() ?? '',
                app_key: w.get_gtk_application_id() || w.get_wm_class() || `pid:${w.get_pid()}`,
                pid: w.get_pid(),
                actor_capture: true,
                broadcast_focus: true,
                focused: surfaces.includes(focus),
                dialog: [Meta.WindowType.DIALOG, Meta.WindowType.MODAL_DIALOG].includes(w.get_window_type()),
                focused_id: focus ? idOf(focus) : null,
                visible: visible(w),
                minimized: w.minimized, covered: covering.length > 0,
                covered_by: covering.map(other => other.get_title() || '(untitled)'),
                popups: popups.map(p => ({id: idOf(p), title: p.get_title() ?? '',
                    rect: rect(p), type: p.get_window_type(),
                    dialog: [Meta.WindowType.DIALOG, Meta.WindowType.MODAL_DIALOG].includes(p.get_window_type())})),
                rect: [r.x, r.y, r.width, r.height],
                screen: [global.screen_width, global.screen_height],
                monitors: Main.layoutManager.monitors.length,
            };
        };
        if (operation === 'list')
            return JSON.stringify(windows.map(describe));
        const window = windows.find(w => idOf(w) === id);
        if (!window)
            throw new Error('Attached window closed or desktop session changed');
        if (/^actor:aetherioncu-[a-zA-Z0-9_-]+$/.test(operation)) {
            // The authorized server created this private temporary directory.
            const dir = GLib.build_filenamev([GLib.get_user_runtime_dir(), operation.slice(6)]);
            const captured_ms = Math.floor(GLib.get_real_time() / 1000);
            const buffers = [window, ...family(window)].map((surface, i) => {
                const actor = surface.get_compositor_private();
                const image = actor?.get_image(null);
                if (!image)
                    throw new Error('Window actor has no readable contents');
                image.writeToPNG(GLib.build_filenamev([dir, `${i}.png`]));
                const b = surface.get_buffer_rect();
                return [b.x, b.y, b.width, b.height];
            });
            return JSON.stringify({...describe(window), buffers, captured_ms});
        } else if (operation === 'close') {
            const state = describe(window);
            if (state.covered || state.minimized)
                throw new Error(state.covered ? 'target_covered' : 'target_minimized');
            window.delete(global.get_current_time());
            return JSON.stringify(state);
        } else if (operation === 'restore') {
            window.unminimize();
        } else if (operation === 'broadcast_focus') {
            const state = describe(window);
            if (!state.visible || state.minimized || [state, ...state.popups].some(s => {
                const [x,y,w,h] = s.rect;
                return x < 0 || y < 0 || w <= 0 || h <= 0 ||
                    x+w > state.screen[0] || y+h > state.screen[1];
            }))
                return JSON.stringify(state);
            const current = global.display.get_focus_window();
            const target = family(window).includes(current) ? current : window;
            target.raise();
            Main.activateWindow(target);
        } else if (operation === 'focus') {
            const state = describe(window);
            if (state.minimized || state.covered)
                return JSON.stringify(state);
            const focus = global.display.get_focus_window();
            if (focus !== window && !family(window).includes(focus))
                Main.activateWindow(window);
        } else if (operation !== 'inspect') {
            throw new Error('Unknown window operation');
        }
        return JSON.stringify(describe(window));
    }
}
