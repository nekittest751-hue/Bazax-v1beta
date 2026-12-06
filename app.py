import os
import json
import time
import secrets
from flask import Flask, render_template, request, session, redirect, url_for, jsonify
from flask_socketio import SocketIO, emit

app = Flask(__name__, template_folder='templates')
app.secret_key = os.getenv("SECRET_KEY", secrets.token_hex(32))
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='eventlet')

PASSWORD = os.getenv("PANEL_PASSWORD", "n2027")
clients = {}
commands_queue = {}

# Ебаная защита от спама
def check_auth():
    return session.get('logged_in', False)

@app.route('/')
def index():
    if not check_auth(): return redirect(url_for('login'))
    return render_template('panel.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        if request.form.get('password') == PASSWORD:
            session['logged_in'] = True
            session.permanent = True
            return redirect(url_for('index'))
        return "Неверный пароль"
    return render_template('login.html')

@app.route('/api/register', methods=['POST'])
def register():
    if not request.is_json: return jsonify({"error": "bad request"}), 400
    data = request.json
    cid = data.get('id')
    if cid:
        clients[cid] = {"id": cid, "os": data.get('os', 'Unknown'), "last_seen": time.time()}
        if cid not in commands_queue: commands_queue[cid] = []
        socketio.emit('update_devices', list(clients.values()))
        return jsonify({"status": "ok"})
    return jsonify({"error": "no id"}), 400

@app.route('/api/get_command/<cid>', methods=['GET'])
def get_cmd(cid):
    if cid in commands_queue and commands_queue[cid]:
        return jsonify(commands_queue[cid].pop(0))
    return jsonify({"command": "none"})

@app.route('/api/result', methods=['POST'])
def result():
    if not request.is_json: return jsonify({"error": "bad request"}), 400
    data = request.json
    socketio.emit('client_result', data)
    return jsonify({"status": "ok"})

@socketio.on('send_command')
def handle_cmd(data):
    if not check_auth(): return
    cid = data.get('client_id')
    if cid in commands_queue:
        commands_queue[cid].append({"command": data['command'], "payload": data.get('payload', '')})
        emit('command_sent', {"status": "ok"})

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host='0.0.0.0', port=port)
