// Copyright (c) 2026-2027 The Nimbus Project.
// SPDX-License-Identifier: AGPL-3.0-only
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {ScreenshotService} from 'resource:///org/gnome/shell/ui/screenshot.js';
import {WindowBridge} from './windowBridge.js';

export default class AetherionCaptureOrb extends Extension {
    enable() {
        const proto = ScreenshotService.prototype;
        this._marker = Gio.File.new_for_path(GLib.build_filenamev([
            GLib.get_user_runtime_dir(), 'aetherion-capture-orb.request',
        ]));
        this._original = proto._flashAsync;
        const original = this._original;
        const extension = this;
        this._replacement = function (shooter) {
            if (!extension._claimCapture())
                return original.call(this, shooter);

            extension._clearOrb();
            return new Promise(resolve => {
                shooter.connect('screenshot_taken', () => {
                    try {
                        if (extension._replacement && !Main.sessionMode.isLocked)
                            extension._pulse();
                    } catch (error) {
                        console.warn(`Aetherion Capture Orb: ${error}`);
                    } finally {
                        resolve();
                    }
                });
            });
        };
        proto._flashAsync = this._replacement;
        this._windowBridge = new WindowBridge();
    }

    _claimCapture() {
        try {
            const [, bytes] = this._marker.load_contents(null);
            const stamp = Number(new TextDecoder().decode(bytes).trim());
            const age = GLib.get_monotonic_time() - stamp;
            if (!Number.isFinite(stamp) || age < 0 || age > 2_000_000)
                return false;
            this._marker.delete(null);
            return true;
        } catch {
            return false;
        }
    }

    _pulse() {
        const monitor = Main.layoutManager.primaryMonitor;
        if (!monitor)
            return;
        const orb = new St.Widget({
            style_class: 'aetherion-capture-orb', reactive: false, visible: true,
        });
        this._orb = orb;
        Main.uiGroup.add_child(orb);
        orb.set_size(54, 54);
        orb.set_position(monitor.x + monitor.width - 86, monitor.y + monitor.height - 86);
        Main.uiGroup.set_child_above_sibling(orb, null);
        this._hold = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 900, () => {
            this._hold = 0;
            orb.ease({opacity: 0, duration: 240,
                mode: Clutter.AnimationMode.EASE_OUT_QUAD,
                onComplete: () => {
                    if (this._orb === orb)
                        this._clearOrb();
                },
            });
            return GLib.SOURCE_REMOVE;
        });
    }

    _clearOrb() {
        if (this._hold) {
            GLib.Source.remove(this._hold);
            this._hold = 0;
        }
        const orb = this._orb;
        this._orb = null;
        orb?.destroy();
    }

    disable() {
        this._windowBridge?.destroy();
        this._windowBridge = null;
        const proto = ScreenshotService.prototype;
        if (proto._flashAsync === this._replacement)
            proto._flashAsync = this._original;
        this._replacement = null;
        this._clearOrb();
    }
}
