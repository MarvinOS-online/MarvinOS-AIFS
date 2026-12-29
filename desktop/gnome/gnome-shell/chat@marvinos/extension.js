// MarvinOS Chat top bar button. Clicking it opens Chat and starts listening.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';

const CHAT_BIN = '/usr/bin/marvinos-chat';
const CHAT_ARGS = ['--listen'];

const ChatButton = GObject.registerClass(
class ChatButton extends PanelMenu.Button {
    constructor() {
        super(0.0, 'MarvinOS Chat', true);
        this.accessible_name = 'MarvinOS Chat Listen';

        this.add_child(new St.Icon({
            icon_name: 'user-available-symbolic',
            style_class: 'system-status-icon',
        }));
    }

    vfunc_event(event) {
        const type = event.type();
        if (type === Clutter.EventType.BUTTON_PRESS ||
            type === Clutter.EventType.TOUCH_BEGIN) {
            if (type === Clutter.EventType.TOUCH_BEGIN || event.get_button() === 1)
                this._launchListen();
            return Clutter.EVENT_STOP;
        }
        if (type === Clutter.EventType.KEY_PRESS) {
            const symbol = event.get_key_symbol();
            if (symbol === Clutter.KEY_Return ||
                symbol === Clutter.KEY_KP_Enter ||
                symbol === Clutter.KEY_space) {
                this._launchListen();
                return Clutter.EVENT_STOP;
            }
        }
        return super.vfunc_event(event);
    }

    _launchListen() {
        try {
            Gio.Subprocess.new(
                [CHAT_BIN, ...CHAT_ARGS],
                Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE,
            );
        } catch (error) {
            logError(error, 'MarvinOS Chat failed to start listening');
            try {
                GLib.spawn_command_line_async(`${CHAT_BIN} --listen`);
            } catch (spawnError) {
                logError(spawnError, 'MarvinOS Chat spawn failed');
            }
        }
    }
});

export default class MarvinOSChatExtension extends Extension {
    enable() {
        this._indicator = new ChatButton();
        // Same status cluster as MarvinOS Voice, placed just after it.
        Main.panel.addToStatusArea(this.uuid, this._indicator, 1, 'right');
    }

    disable() {
        this._indicator?.destroy();
        this._indicator = null;
    }
}
