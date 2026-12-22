"use strict";
var __createBinding = (this && this.__createBinding) || (Object.create ? (function(o, m, k, k2) {
    if (k2 === undefined) k2 = k;
    var desc = Object.getOwnPropertyDescriptor(m, k);
    if (!desc || ("get" in desc ? !m.__esModule : desc.writable || desc.configurable)) {
      desc = { enumerable: true, get: function() { return m[k]; } };
    }
    Object.defineProperty(o, k2, desc);
}) : (function(o, m, k, k2) {
    if (k2 === undefined) k2 = k;
    o[k2] = m[k];
}));
var __setModuleDefault = (this && this.__setModuleDefault) || (Object.create ? (function(o, v) {
    Object.defineProperty(o, "default", { enumerable: true, value: v });
}) : function(o, v) {
    o["default"] = v;
});
var __importStar = (this && this.__importStar) || (function () {
    var ownKeys = function(o) {
        ownKeys = Object.getOwnPropertyNames || function (o) {
            var ar = [];
            for (var k in o) if (Object.prototype.hasOwnProperty.call(o, k)) ar[ar.length] = k;
            return ar;
        };
        return ownKeys(o);
    };
    return function (mod) {
        if (mod && mod.__esModule) return mod;
        var result = {};
        if (mod != null) for (var k = ownKeys(mod), i = 0; i < k.length; i++) if (k[i] !== "default") __createBinding(result, mod, k[i]);
        __setModuleDefault(result, mod);
        return result;
    };
})();
Object.defineProperty(exports, "__esModule", { value: true });
exports.activate = activate;
exports.deactivate = deactivate;
const vscode = __importStar(require("vscode"));
const ws_1 = require("ws");
let wss = null;
let currentPort = 8766;
let connectedClientsCount = 0;
let statusBarItem;
let outputChannel;
function activate(context) {
    outputChannel = vscode.window.createOutputChannel('Aero Bridge');
    context.subscriptions.push(outputChannel);
    log('Aero Bridge extension activating...');
    // Setup Status Bar Item
    statusBarItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
    statusBarItem.command = 'aero-bridge.status';
    context.subscriptions.push(statusBarItem);
    updateStatusBar('stopped');
    // Register commands
    context.subscriptions.push(vscode.commands.registerCommand('aero-bridge.startServer', async () => {
        const config = vscode.workspace.getConfiguration('aeroBridge');
        const port = config.get('port', 8766);
        await startServer(port);
    }), vscode.commands.registerCommand('aero-bridge.stopServer', async () => {
        await stopServer();
        vscode.window.showInformationMessage('Aero Bridge: WebSocket server stopped.');
    }), vscode.commands.registerCommand('aero-bridge.restartServer', async () => {
        await stopServer();
        const config = vscode.workspace.getConfiguration('aeroBridge');
        const port = config.get('port', 8766);
        await startServer(port);
        vscode.window.showInformationMessage(`Aero Bridge: WebSocket server restarted on port ${port}.`);
    }), vscode.commands.registerCommand('aero-bridge.status', () => {
        showStatusQuickPick();
    }));
    // Auto-start server if enabled
    const config = vscode.workspace.getConfiguration('aeroBridge');
    const autoStart = config.get('autoStart', true);
    currentPort = config.get('port', 8766);
    if (autoStart) {
        startServer(currentPort);
    }
    // Listen for config changes
    context.subscriptions.push(vscode.workspace.onDidChangeConfiguration(async (e) => {
        if (e.affectsConfiguration('aeroBridge.port')) {
            const newPort = vscode.workspace.getConfiguration('aeroBridge').get('port', 8766);
            if (newPort !== currentPort && wss) {
                log(`Port configuration changed to ${newPort}. Restarting server...`);
                await stopServer();
                await startServer(newPort);
            }
        }
    }));
    // Register disposal cleanup
    context.subscriptions.push({
        dispose: () => {
            stopServer();
        }
    });
    log('Aero Bridge extension activated successfully.');
}
function deactivate() {
    return stopServer();
}
/**
 * Starts the WebSocket server on the specified port.
 */
async function startServer(port) {
    if (wss) {
        log('Server already running. Stopping previous instance...');
        await stopServer();
    }
    return new Promise((resolve) => {
        currentPort = port;
        updateStatusBar('starting');
        log(`Starting WebSocket server on ws://localhost:${port}...`);
        try {
            wss = new ws_1.WebSocketServer({ host: '127.0.0.1', port });
            wss.on('listening', () => {
                log(`⚡ Aero Bridge listening on ws://localhost:${port}`);
                updateStatusBar('running');
                statusBarItem.show();
                resolve();
            });
            wss.on('connection', (ws, req) => {
                // CSWSH protection: reject any browser-originated WebSocket connection carrying an Origin header.
                if (req.headers.origin !== undefined) {
                    log(`Blocked WebSocket connection with Origin='${String(req.headers.origin)}' (CSWSH protection).`);
                    try {
                        ws.close(1008, 'Forbidden Origin');
                    }
                    catch {
                        ws.terminate();
                    }
                    return;
                }
                connectedClientsCount++;
                const clientIp = req.socket.remoteAddress || 'unknown';
                log(`Client connected from ${clientIp}. Total clients: ${connectedClientsCount}`);
                updateStatusBar('running');
                ws.on('message', async (data) => {
                    await handleIncomingMessage(ws, data.toString());
                });
                ws.on('close', () => {
                    connectedClientsCount = Math.max(0, connectedClientsCount - 1);
                    log(`Client disconnected. Total clients: ${connectedClientsCount}`);
                    updateStatusBar('running');
                });
                ws.on('error', (err) => {
                    log(`Client error: ${err.message}`);
                });
            });
            wss.on('error', (err) => {
                if (err.code === 'EADDRINUSE') {
                    log(`❌ Error: Port ${port} is already in use.`);
                    updateStatusBar('error', `Port ${port} in use`);
                    vscode.window.showErrorMessage(`Aero Bridge: Port ${port} is already in use by another process.`, 'Change Port', 'Retry').then(async (selection) => {
                        if (selection === 'Retry') {
                            startServer(port);
                        }
                        else if (selection === 'Change Port') {
                            const input = await vscode.window.showInputBox({
                                prompt: 'Enter new port for Aero Bridge WebSocket server (recommended: 8766)',
                                value: port === 8765 ? '8766' : String(port)
                            });
                            if (input && !isNaN(Number(input))) {
                                const newPort = Number(input);
                                await vscode.workspace.getConfiguration('aeroBridge').update('port', newPort, vscode.ConfigurationTarget.Global);
                                startServer(newPort);
                            }
                        }
                    });
                }
                else {
                    log(`❌ Server error: ${err.message}`);
                    updateStatusBar('error', err.message);
                }
                resolve();
            });
        }
        catch (err) {
            log(`❌ Failed to create WebSocket server: ${err?.message || err}`);
            updateStatusBar('error', err?.message || 'Failed to start');
            resolve();
        }
    });
}
/**
 * Stops the WebSocket server and disconnects clients cleanly.
 */
function stopServer() {
    return new Promise((resolve) => {
        const serverToClose = wss;
        wss = null;
        connectedClientsCount = 0;
        updateStatusBar('stopped');
        if (!serverToClose) {
            resolve();
            return;
        }
        try {
            for (const client of serverToClose.clients) {
                try {
                    if (client.readyState === ws_1.WebSocket.OPEN || client.readyState === ws_1.WebSocket.CONNECTING) {
                        client.close(1000, 'Server stopping');
                    }
                }
                catch {
                    // ignore per-client close failures
                }
            }
            let settled = false;
            const finish = () => {
                if (!settled) {
                    settled = true;
                    resolve();
                }
            };
            const timer = setTimeout(finish, 800);
            serverToClose.close(() => {
                clearTimeout(timer);
                log('WebSocket server stopped.');
                finish();
            });
        }
        catch (err) {
            log(`Error while closing server: ${err?.message || err}`);
            resolve();
        }
    });
}
/**
 * Handles incoming WebSocket text messages from Aero.
 */
async function handleIncomingMessage(ws, rawMessage) {
    log(`📥 Received message: ${rawMessage}`);
    let parsed;
    try {
        parsed = JSON.parse(rawMessage);
    }
    catch (err) {
        const errorResponse = {
            status: 'error',
            error: `Invalid JSON format: ${err instanceof Error ? err.message : String(err)}`,
            timestamp: Date.now()
        };
        sendJson(ws, errorResponse);
        return;
    }
    if (!parsed.action || typeof parsed.action !== 'string') {
        const errorResponse = {
            status: 'error',
            error: "Message must contain an 'action' string property. E.g.: { \"action\": \"trigger_review\", \"payload\": \"...\" }",
            timestamp: Date.now()
        };
        sendJson(ws, errorResponse);
        return;
    }
    const { action, payload, args } = parsed;
    try {
        const executionResult = await executeAction(action, payload, args, parsed);
        const successResponse = {
            status: 'success',
            action: action,
            command: executionResult.commandId,
            message: executionResult.message,
            result: executionResult.result,
            timestamp: Date.now()
        };
        sendJson(ws, successResponse);
        // Notify user in status bar or toast
        const config = vscode.workspace.getConfiguration('aeroBridge');
        if (config.get('showNotifications', true)) {
            vscode.window.setStatusBarMessage(`$(zap) Aero: Executed '${action}'`, 4000);
        }
    }
    catch (err) {
        const errorMessage = err?.message || String(err);
        log(`❌ Execution error for action '${action}': ${errorMessage}`);
        const errorResponse = {
            status: 'error',
            action: action,
            error: errorMessage,
            timestamp: Date.now()
        };
        sendJson(ws, errorResponse);
    }
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
function extractPromptText(payload) {
    if (typeof payload === 'string') {
        return payload.trim();
    }
    if (payload && typeof payload === 'object') {
        const candidate = payload.prompt ?? payload.query ?? payload.text ?? payload.message ?? '';
        return typeof candidate === 'string' ? candidate.trim() : '';
    }
    return '';
}
async function runAntigravityAction(availableCommands, payload, options = {}) {
    const promptText = extractPromptText(payload);
    const isPing = promptText.toLowerCase() === 'ping';
    const wantsReview = Boolean(options.review || (payload && typeof payload === 'object' && payload.review));
    const wantsNewConv = Boolean(options.newConversation || (payload && typeof payload === 'object' && payload.newConversation));
    const executed = [];
    let clipboardWritten = false;
    let focusedChat = false;
    let submittedInIde = false;
    if (promptText && !isPing) {
        await vscode.env.clipboard.writeText(promptText);
        clipboardWritten = true;
    }
    if (wantsNewConv && availableCommands.has('antigravity.startNewConversation')) {
        await vscode.commands.executeCommand('antigravity.startNewConversation');
        executed.push('antigravity.startNewConversation');
        await sleep(150);
    }
    if (availableCommands.has('antigravity.panel.focus')) {
        await vscode.commands.executeCommand('antigravity.panel.focus');
        executed.push('antigravity.panel.focus');
        await sleep(100);
    }
    if (wantsReview) {
        const editor = vscode.window.activeTextEditor;
        if (editor && !editor.selection.isEmpty && availableCommands.has('antigravity.insertSnippet')) {
            await vscode.commands.executeCommand('antigravity.insertSnippet');
            executed.push('antigravity.insertSnippet');
        }
        else if (editor && availableCommands.has('antigravity.addFileToChat')) {
            await vscode.commands.executeCommand('antigravity.addFileToChat');
            executed.push('antigravity.addFileToChat');
        }
    }
    if (availableCommands.has('antigravity.toggleChatFocus')) {
        await vscode.commands.executeCommand('antigravity.toggleChatFocus', 'focus');
        executed.push('antigravity.toggleChatFocus');
        focusedChat = true;
        await sleep(120);
    }
    else if (executed.includes('antigravity.panel.focus')) {
        focusedChat = true;
    }
    if (promptText && !isPing && options.submit !== false && availableCommands.has('antigravity.sendTextToChat')) {
        try {
            await vscode.commands.executeCommand('antigravity.sendTextToChat', promptText);
            executed.push('antigravity.sendTextToChat');
            submittedInIde = true;
        }
        catch (_e) {
        }
    }
    if (executed.length > 0) {
        const primaryCommand = executed[0];
        const readyForPaste = Boolean(promptText && !isPing && focusedChat && !submittedInIde);
        log(`Antigravity routed via: ${executed.join(' -> ')} (clipboard=${clipboardWritten}, focusedChat=${focusedChat}, submitted=${submittedInIde})`);
        return {
            commandId: primaryCommand,
            message: `Routed to Antigravity (${executed.join(', ')})`,
            result: { executed, clipboardWritten, focusedChat, submittedInIde, readyForPaste }
        };
    }
    const editor = vscode.window.activeTextEditor;
    const fileName = editor ? editor.document.fileName : 'workspace';
    vscode.window.showInformationMessage(`[Aero Bridge] Antigravity commands unavailable for ${fileName}; prompt copied to clipboard.`);
    throw new Error('Antigravity extension commands are not registered or active in VS Code (prompt copied to clipboard).');
}
const SAFE_COMMAND_PREFIXES = [
    'antigravity.',
    'workbench.action.files.save',
    'editor.action.'
];
const SAFE_EXACT_COMMANDS = new Set([
    'workbench.action.terminal.toggleTerminal',
    'workbench.action.terminal.focus'
]);
function isAllowedDirectCommand(commandId, customMap) {
    if (Object.values(customMap || {}).includes(commandId)) {
        return true;
    }
    if (SAFE_EXACT_COMMANDS.has(commandId)) {
        return true;
    }
    return SAFE_COMMAND_PREFIXES.some(prefix => commandId.startsWith(prefix));
}
/**
 * Maps an Aero action to VS Code command(s) and executes it.
 */
async function executeAction(action, payload, args, rawMsg = {}) {
    // 1. Check custom user configuration mappings
    const config = vscode.workspace.getConfiguration('aeroBridge');
    const customMap = config.get('customActionMap', {});
    if (Object.prototype.hasOwnProperty.call(customMap, action)) {
        const targetCommand = customMap[action];
        log(`Executing mapped command '${targetCommand}' for action '${action}'...`);
        const cmdArgs = Array.isArray(args) ? args : (payload !== undefined ? [payload] : []);
        const res = await vscode.commands.executeCommand(targetCommand, ...cmdArgs);
        return {
            commandId: targetCommand,
            message: `Executed custom mapped command: ${targetCommand}`,
            result: res
        };
    }
    // 2. Built-in action resolvers (strictly Antigravity — never Copilot)
    const availableCommands = new Set(await vscode.commands.getCommands(true));
    switch (action) {
        case 'trigger_antigravity': {
            return await runAntigravityAction(availableCommands, payload, {
                review: Boolean(rawMsg.review || (payload && typeof payload === 'object' && payload.review)),
                newConversation: Boolean(rawMsg.newConversation || (payload && typeof payload === 'object' && payload.newConversation)),
                submit: rawMsg.submit !== false
            });
        }
        case 'trigger_review': {
            return await runAntigravityAction(availableCommands, payload, { review: true });
        }
        case 'trigger_chat': {
            return await runAntigravityAction(availableCommands, payload, { review: false });
        }
        // Additional common editor voice actions
        case 'save':
        case 'save_file': {
            await vscode.commands.executeCommand('workbench.action.files.save');
            return { commandId: 'workbench.action.files.save', message: 'Current file saved' };
        }
        case 'save_all': {
            await vscode.commands.executeCommand('workbench.action.files.saveAll');
            return { commandId: 'workbench.action.files.saveAll', message: 'All files saved' };
        }
        case 'format_document':
        case 'format': {
            await vscode.commands.executeCommand('editor.action.formatDocument');
            return { commandId: 'editor.action.formatDocument', message: 'Document formatted' };
        }
        case 'toggle_terminal':
        case 'terminal': {
            await vscode.commands.executeCommand('workbench.action.terminal.toggleTerminal');
            return { commandId: 'workbench.action.terminal.toggleTerminal', message: 'Terminal toggled' };
        }
        case 'quick_open': {
            await vscode.commands.executeCommand('workbench.action.quickOpen');
            return { commandId: 'workbench.action.quickOpen', message: 'Quick Open triggered' };
        }
        case 'command_palette': {
            await vscode.commands.executeCommand('workbench.action.showCommands');
            return { commandId: 'workbench.action.showCommands', message: 'Command Palette opened' };
        }
        default: {
            // 3. Safe direct execution: allowlisted VS Code command prefixes / customActionMap only
            if (availableCommands.has(action)) {
                if (!isAllowedDirectCommand(action, customMap)) {
                    throw new Error(`Command '${action}' is not in the Aero Bridge allowlist. Configure it in 'aeroBridge.customActionMap' if needed.`);
                }
                log(`Executing allowlisted VS Code command: ${action}`);
                const cmdArgs = Array.isArray(args) ? args : (payload !== undefined ? [payload] : []);
                const res = await vscode.commands.executeCommand(action, ...cmdArgs);
                return {
                    commandId: action,
                    message: `Executed command: ${action}`,
                    result: res
                };
            }
            // If action wasn't found
            throw new Error(`Unknown action '${action}'. Configure it in 'aeroBridge.customActionMap' or send an allowlisted VS Code command ID.`);
        }
    }
}
/**
 * Sends a JSON string to a WebSocket client.
 */
function sendJson(ws, data) {
    if (ws.readyState === ws_1.WebSocket.OPEN) {
        const jsonStr = JSON.stringify(data);
        ws.send(jsonStr);
        log(`📤 Replied: ${jsonStr}`);
    }
}
/**
 * Logs messages to the Aero Bridge OutputChannel and console.
 */
function log(msg) {
    const timestamp = new Date().toLocaleTimeString();
    const line = `[${timestamp}] ${msg}`;
    outputChannel.appendLine(line);
    console.log(`[Aero Bridge] ${line}`);
}
/**
 * Updates the status bar UI.
 */
function updateStatusBar(status, errorDetail) {
    switch (status) {
        case 'running':
            statusBarItem.text = `$(radio-tower) Aero: ${currentPort}`;
            statusBarItem.tooltip = `Aero Bridge: Active on ws://127.0.0.1:${currentPort}\nConnected clients: ${connectedClientsCount}\nClick to view options`;
            statusBarItem.backgroundColor = undefined;
            statusBarItem.show();
            break;
        case 'starting':
            statusBarItem.text = `$(sync~spin) Aero: Starting...`;
            statusBarItem.tooltip = `Aero Bridge: Initializing server on port ${currentPort}...`;
            statusBarItem.show();
            break;
        case 'stopped':
            statusBarItem.text = `$(circle-slash) Aero: Stopped`;
            statusBarItem.tooltip = `Aero Bridge: Server stopped. Click to start.`;
            statusBarItem.show();
            break;
        case 'error':
            statusBarItem.text = `$(error) Aero: Error`;
            statusBarItem.tooltip = `Aero Bridge: ${errorDetail || 'Error occurred'}. Click for options.`;
            statusBarItem.backgroundColor = new vscode.ThemeColor('statusBarItem.errorBackground');
            statusBarItem.show();
            break;
    }
}
/**
 * Shows interactive quick pick menu when clicking the status bar item.
 */
async function showStatusQuickPick() {
    const isRunning = wss !== null;
    const items = [
        {
            label: isRunning ? '$(stop) Stop Server' : '$(play) Start Server',
            description: isRunning ? `Stop server on port ${currentPort}` : `Start server on port ${currentPort}`,
            detail: isRunning ? 'Stops listening for Aero voice commands' : 'Starts listening on ws://127.0.0.1:' + currentPort
        },
        {
            label: '$(sync) Restart Server',
            description: `Restart server on port ${currentPort}`,
            detail: 'Re-binds the WebSocket port'
        },
        {
            label: '$(output) Show Output Logs',
            description: 'Open the Aero Bridge output channel',
            detail: 'View connection and message history'
        },
        {
            label: '$(gear) Configure Port',
            description: `Current port: ${currentPort}`,
            detail: 'Change the listening port in settings'
        }
    ];
    const selected = await vscode.window.showQuickPick(items, {
        placeHolder: `Aero Bridge Status: ${isRunning ? `Active (ws://127.0.0.1:${currentPort}, ${connectedClientsCount} clients)` : 'Stopped'}`
    });
    if (!selected) {
        return;
    }
    if (selected.label.includes('Start Server')) {
        await startServer(currentPort);
    }
    else if (selected.label.includes('Stop Server')) {
        stopServer();
    }
    else if (selected.label.includes('Restart Server')) {
        stopServer();
        await startServer(currentPort);
    }
    else if (selected.label.includes('Show Output Logs')) {
        outputChannel.show();
    }
    else if (selected.label.includes('Configure Port')) {
        const input = await vscode.window.showInputBox({
            prompt: 'Enter new port for Aero Bridge WebSocket server',
            value: String(currentPort)
        });
        if (input && !isNaN(Number(input))) {
            const newPort = Number(input);
            await vscode.workspace.getConfiguration('aeroBridge').update('port', newPort, vscode.ConfigurationTarget.Global);
            stopServer();
            await startServer(newPort);
        }
    }
}
//# sourceMappingURL=extension.js.map