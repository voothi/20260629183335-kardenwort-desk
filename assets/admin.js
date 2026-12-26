/**
 * Kardenwort Desk Admin Panel - Frontend Controller
 * Utilitarian Minimalist Edition
 */

let initialToken = '';
if (typeof document !== 'undefined') {
    const bootEl = document.getElementById('kardenwort-admin-bootstrap');
    const rawBoot = bootEl ? String(bootEl.textContent || '').trim() : '';
    if (rawBoot) {
        let parsedBoot;
        try {
            parsedBoot = JSON.parse(rawBoot);
        } catch (e) {
            console.error('[Admin] Malformed #kardenwort-admin-bootstrap JSON:', e);
            throw new Error('Malformed #kardenwort-admin-bootstrap JSON: ' + (e && e.message ? e.message : String(e)));
        }
        if (parsedBoot && typeof parsedBoot.api_token === 'string' && parsedBoot.api_token) {
            initialToken = parsedBoot.api_token;
        }
    }
}

// State Management
const state = {
    token: initialToken,
    activeTab: 'tab-tree',
    projectTree: [],
    deletedSessions: [],
    deletedProjects: [],
    telemetry: null,
    projectMaterialize: {},
    adminMutationEpoch: 0,
    sessionsExplorer: {
        sessions: [],
        totalCount: 0,
        page: 1,
        pageSize: 50,
        query: '',
        language: '',
        assigned: '',
        loading: false,
        status: 'ready',
        generation: 0,
        acceptedGeneration: 0,
        acceptedFilter: {},
        acceptedFilterKey: '["","",""]',
        acceptedTotalCount: 0,
        acceptedPage: 1,
        acceptedMembershipFingerprint: null,
        pendingBatchAction: null,
        batchMutationInFlight: false,
        selectedZids: new Set(),
        allMatching: false,
        excludedZids: new Set(),
        lastClickedIndex: null
    }
};
if (typeof window !== 'undefined') {
    window.state = state;
}

function safeAdminBaseName(raw) {
    if (typeof raw !== 'string' || !raw) return '';
    const parts = raw.split(/[\\/]/);
    return parts[parts.length - 1] || '';
}

function formatAdminExportFailureDetails(parsed) {
    const details = parsed && typeof parsed === 'object' ? parsed.details : null;
    if (!details || typeof details !== 'object') return '';
    const fx = details.export_effects && typeof details.export_effects === 'object' ? details.export_effects : null;
    const comps = (fx && Array.isArray(fx.components) && fx.components)
        || (Array.isArray(details.components) && details.components)
        || [];
    const opId = (fx && typeof fx.operation_id === 'string' && fx.operation_id)
        || (typeof details.operation_id === 'string' && details.operation_id)
        || '';
    const hint = (fx && typeof fx.reconciliation === 'string' && fx.reconciliation)
        || (typeof details.reconciliation === 'string' && details.reconciliation)
        || '';
    const parts = [];
    if (opId) parts.push(`[${opId}]`);
    if (comps.length) {
        const compStr = comps.map((c) => {
            const item = c || {};
            const lbl = safeAdminBaseName(item.label) || String(item.role || 'artifact');
            return `${lbl}: ${typeof item.state === 'string' ? item.state : 'unknown'}`;
        }).join(', ');
        parts.push(`(${compStr})`);
    }
    if (hint) parts.push(hint);
    return parts.join(' ');
}

// Helper: Extract clean error text + optional structured details from HTTP error responses
async function parseResponseErrorInfo(response) {
    const statusLabel = `HTTP ${response.status}${response.statusText ? ' ' + response.statusText : ''}`;
    let rawText = '';
    try {
        if (typeof response.text === 'function') {
            rawText = await response.text();
        }
    } catch (e) {
        return { message: statusLabel, details: null };
    }
    const trimmed = String(rawText || '').trim();
    if (!trimmed) {
        return { message: statusLabel, details: null };
    }
    try {
        const parsed = JSON.parse(trimmed);
        if (parsed && typeof parsed === 'object') {
            const baseMsg = parsed.message || parsed.error || statusLabel;
            const extra = formatAdminExportFailureDetails(parsed);
            const fullMsg = extra && !String(baseMsg).includes(extra) ? `${baseMsg} ${extra}` : baseMsg;
            return { message: fullMsg, details: parsed.details || null };
        }
    } catch (e) {
        let snippet = trimmed;
        if (typeof DOMParser !== 'undefined' && /<[a-zA-Z]/.test(trimmed)) {
            const doc = new DOMParser().parseFromString(trimmed, 'text/html');
            snippet = (doc && doc.body && doc.body.textContent) ? doc.body.textContent : trimmed;
        }
        snippet = String(snippet).replace(/\s+/g, ' ').trim().slice(0, 140);
        return { message: snippet ? `${statusLabel}: ${snippet}` : statusLabel, details: null };
    }
    return { message: statusLabel, details: null };
}

async function parseResponseErrorMessage(response) {
    const info = await parseResponseErrorInfo(response);
    return info.message;
}

// Helper: Populate <select> safely via DOM nodes (never raw HTML interpolation)
function populateSelectOptions(selectEl, items) {
    if (!selectEl) return;
    selectEl.textContent = '';
    for (const item of items) {
        const opt = document.createElement('option');
        opt.value = String(item.value !== undefined && item.value !== null ? item.value : '');
        opt.textContent = String(item.label !== undefined && item.label !== null ? item.label : '');
        selectEl.appendChild(opt);
    }
}

// Helper: Authenticated bounded download using X-API-Token header and Blob URL cleanup
const MAX_ADMIN_DOWNLOAD_BYTES = 64 * 1024 * 1024;
const MAX_ADMIN_IMPORT_TSV_BYTES = 10 * 1024 * 1024;

function triggerBlobDownload(blob, filename) {
    if (typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') {
        return;
    }
    const objectUrl = URL.createObjectURL(blob);
    try {
        const link = document.createElement('a');
        link.href = objectUrl;
        link.download = filename;
        link.className = 'is-hidden';
        document.body.appendChild(link);
        link.click();
        link.remove();
    } finally {
        if (typeof URL.revokeObjectURL === 'function') {
            setTimeout(() => URL.revokeObjectURL(objectUrl), 10000);
        }
    }
}

function resolveDownloadFilename(response, fallbackFilename) {
    const disposition = response && response.headers && typeof response.headers.get === 'function'
        ? (response.headers.get('content-disposition') || '')
        : '';
    const match = disposition.match(/filename="([^"]+)"|filename=([^;\s]+)/i);
    if (match) {
        const candidate = (match[1] || match[2] || '').trim().replace(/[\\/:*?"<>|]/g, '_');
        if (candidate) return candidate;
    }
    return fallbackFilename;
}

async function downloadAuthenticatedBlob(endpoint, filename, maxBytes = MAX_ADMIN_DOWNLOAD_BYTES, options = {}) {
    const headers = {};
    if (state.token) {
        headers['X-API-Token'] = state.token;
    }
    const fetchOpts = options && options.signal ? { headers, signal: options.signal } : { headers };
    const response = await fetch(endpoint, fetchOpts);
    if (options && typeof options.shouldContinue === 'function' && !options.shouldContinue()) return false;
    if (!response.ok) {
        const errMsg = await parseResponseErrorMessage(response);
        throw new Error(errMsg);
    }
    const contentLen = response.headers && typeof response.headers.get === 'function'
        ? parseInt(response.headers.get('content-length') || '', 10)
        : NaN;
    if (!Number.isNaN(contentLen) && contentLen > maxBytes) {
        throw new Error(`Download exceeds maximum allowed size (${Math.round(maxBytes / (1024 * 1024))} MB)`);
    }
    const blob = typeof response.blob === 'function'
        ? await response.blob()
        : new Blob([await response.text()]);
    if (options && typeof options.shouldContinue === 'function' && !options.shouldContinue()) return false;
    if (blob.size > maxBytes) {
        throw new Error(`Download exceeds maximum allowed size (${Math.round(maxBytes / (1024 * 1024))} MB)`);
    }
    triggerBlobDownload(blob, resolveDownloadFilename(response, filename));
    return true;
}

let authErrorToastShown = false;
let activeAuthToastEl = null;

function clearAuthErrorToastState() {
    authErrorToastShown = false;
    activeAuthToastEl = null;
}

function isAuthErrorToastActive() {
    if (!authErrorToastShown) return false;
    if (activeAuthToastEl && !activeAuthToastEl.isConnected) {
        clearAuthErrorToastState();
        return false;
    }
    return true;
}

function handleAdminActionError(context, err) {
    console.error(`[Admin] ${context}:`, err);
    if (!err || !err._toastShown) {
        showToast(`${context}: ${err && err.message ? err.message : 'Unknown error'}`, 'error');
    }
}

// Helper: HTTP Request with API Token (header-only; never append URL tokens)
async function apiFetch(endpoint, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    if (state.token) {
        headers['X-API-Token'] = state.token;
    }
    headers['Content-Type'] = headers['Content-Type'] || 'application/json';

    try {
        const response = await fetch(endpoint, { ...options, headers });
        if (!response.ok) {
            const errInfo = await parseResponseErrorInfo(response);
            const httpErr = new Error(errInfo.message);
            httpErr.status = response.status;
            if (errInfo.details) {
                httpErr.details = errInfo.details;
            }
            throw httpErr;
        }
        clearAuthErrorToastState();
        const rawText = typeof response.text === 'function' ? await response.text() : '';
        if (!rawText || !rawText.trim()) {
            return {};
        }
        let data;
        try {
            data = JSON.parse(rawText);
        } catch (parseErr) {
            throw new Error(`HTTP ${response.status}: Invalid JSON response from server`);
        }
        return data.data !== undefined ? data.data : data;
    } catch (err) {
        if ((err && err.name === 'AbortError') || (options && options.signal && options.signal.aborted)) {
            throw err;
        }
        const isAuthErr = Boolean(err && (err.status === 401 || err.status === 403));
        if (isAuthErr) {
            if (!isAuthErrorToastActive()) {
                authErrorToastShown = true;
                activeAuthToastEl = showToast(err.message, 'error', {
                    isAuthError: true,
                    onDismiss: () => {
                        if (!activeAuthToastEl || !activeAuthToastEl.isConnected) {
                            clearAuthErrorToastState();
                        }
                    }
                });
            }
        } else {
            showToast(err.message, 'error');
        }
        if (err && typeof err === 'object') {
            err._toastShown = true;
        }
        throw err;
    }
}

// Toast Notifications (Minimalist & Plaintext)
function showToast(message, type = 'info', options = {}) {
    const container = document.getElementById('toast-container');
    if (!container) return null;
    const toast = document.createElement('div');
    toast.className = `toast ${type}`;
    toast.setAttribute('data-testid', 'admin-toast');
    toast.setAttribute('role', type === 'error' ? 'alert' : 'status');
    if (options && options.isAuthError) {
        toast.dataset.toastKind = 'auth-error';
    }
    const prefix = type === 'success' ? '[OK]' : type === 'error' ? '[ERR]' : '[INFO]';
    toast.innerHTML = `<span>${prefix}</span> <span>${escapeHtml(message)}</span>`;
    const dismiss = () => {
        if (toast.isConnected) toast.remove();
        if (options && typeof options.onDismiss === 'function') options.onDismiss();
    };
    toast.addEventListener('click', dismiss);
    container.appendChild(toast);
    setTimeout(dismiss, 4000);
    return toast;
}

function escapeHtml(str) {
    if (!str) return '';
    return String(str).replace(/[&<>"']/g, m => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[m]));
}

// Initialize Application
document.addEventListener('DOMContentLoaded', () => {
    initAuthToken();
    initTabs();
    initModals();
    initSessionsExplorer();
    initMaintenance();
    document.addEventListener('click', (e) => {
        if (e.target && e.target.closest && e.target.closest('button, .nav-tab') && !e.target.closest('#toast-container')) {
            clearAuthErrorToastState();
        }
    }, true);

    // Initial Load
    checkServerHealth();
    loadProjectTree();
    loadSessionsExplorer();
    loadTrash();
    loadTelemetry();
});

// ---------------------------------------------------------------------------
// 1. Auth & Server Status
// ---------------------------------------------------------------------------
function initAuthToken() {
    const tokenInput = document.getElementById('api-token-input');
    const saveTokenBtn = document.getElementById('save-token-btn');

    if (tokenInput && state.token) {
        tokenInput.value = state.token;
    }

    if (saveTokenBtn) {
        saveTokenBtn.addEventListener('click', () => {
            state.token = tokenInput ? tokenInput.value.trim() : '';
            clearAuthErrorToastState();
            showToast('Token saved', 'success');
            checkServerHealth();
            refreshCurrentTab();
        });
    }
}

async function checkServerHealth() {
    const statusPill = document.getElementById('server-status-pill');
    const statusText = document.getElementById('server-status-text');
    try {
        const data = await apiFetch('/api/v1/health');
        if (data.ok) {
            statusPill.className = 'status-pill online';
            statusText.textContent = `Online (Port ${data.controller?.port || 18335})`;
        }
    } catch (e) {
        statusPill.className = 'status-pill error';
        statusText.textContent = 'Disconnected / Auth Error';
    }
}

// ---------------------------------------------------------------------------
// 2. Navigation Tabs
// ---------------------------------------------------------------------------
function initTabs() {
    document.querySelectorAll('.nav-tab').forEach(tabBtn => {
        tabBtn.addEventListener('click', () => {
            document.querySelectorAll('.nav-tab').forEach(b => {
                b.classList.remove('active');
                b.setAttribute('aria-selected', 'false');
            });
            document.querySelectorAll('.tab-pane').forEach(p => p.classList.remove('active'));

            tabBtn.classList.add('active');
            tabBtn.setAttribute('aria-selected', 'true');
            const targetId = tabBtn.getAttribute('data-tab');
            const targetPane = document.getElementById(targetId);
            if (targetPane) {
                targetPane.classList.add('active');
                state.activeTab = targetId;
                refreshCurrentTab();
            }
        });
    });

    document.getElementById('btn-refresh-tree').addEventListener('click', loadProjectTree);
    document.getElementById('btn-refresh-sessions').addEventListener('click', () => loadSessionsExplorer(true));
    document.getElementById('btn-refresh-trash').addEventListener('click', loadTrash);
    document.getElementById('btn-refresh-telemetry').addEventListener('click', loadTelemetry);
}

function refreshCurrentTab() {
    if (state.activeTab === 'tab-tree') loadProjectTree();
    else if (state.activeTab === 'tab-sessions') loadSessionsExplorer();
    else if (state.activeTab === 'tab-trash') loadTrash();
    else if (state.activeTab === 'tab-telemetry') loadTelemetry();
}

// ---------------------------------------------------------------------------
// 3. Project Tree Explorer
// ---------------------------------------------------------------------------
async function loadProjectTree() {
    const container = document.getElementById('project-tree-container');
    try {
        const res = await apiFetch('/api/v1/admin/projects');
        state.projectTree = res.projects || [];
        renderProjectTree(state.projectTree, container);
    } catch (e) {
        const detail = (e && e.message && e.status !== 401 && e.status !== 403)
            ? e.message
            : 'Failed to load project tree. Verify token or server connection.';
        container.innerHTML = `<div class="empty-state" data-testid="admin-project-tree-error">${escapeHtml(detail)}</div>`;
    }
}

function renderProjectTree(nodes, container) {
    if (!nodes || nodes.length === 0) {
        container.innerHTML = `<div class="empty-state">No projects found.</div>`;
        return;
    }

    container.innerHTML = '';
    const rootList = document.createElement('div');
    rootList.className = 'tree-roots';

    nodes.forEach(node => {
        rootList.appendChild(createNodeElement(node));
    });
    container.appendChild(rootList);
}

function createNodeElement(node) {
    const nodeWrapper = document.createElement('div');
    nodeWrapper.className = 'tree-node';
    nodeWrapper.setAttribute('data-id', node.id);
    nodeWrapper.setAttribute('data-testid', 'admin-project-node');

    const hasChildren = (node.children && node.children.length > 0) || (node.sessions && node.sessions.length > 0);

    const card = document.createElement('div');
    card.className = 'node-card';
    card.innerHTML = `
        <div class="node-info">
            <span class="node-toggle" role="button" data-testid="admin-project-toggle" data-id="${node.id}">${hasChildren ? '▼' : '·'}</span>
            <span class="node-title">${escapeHtml(node.title)}</span>
            <span class="node-slug">${escapeHtml(node.slug)}</span>
            ${node.description ? `<span class="node-desc">${escapeHtml(node.description)}</span>` : ''}
        </div>
        <div class="node-actions">
            <button class="btn btn-primary btn-sm btn-open-desk" data-testid="admin-project-open-desk" data-id="${node.id}" title="Open Desk View">Desk</button>
            <button class="btn btn-secondary btn-sm btn-open-dict" data-testid="admin-project-open-dict" data-id="${node.id}" title="Open Dict View">Dict</button>
            <button class="btn btn-secondary btn-sm btn-export-deck" data-testid="admin-project-export-deck" data-id="${node.id}" title="Export Deck">Export Deck</button>
            <button class="btn btn-secondary btn-sm btn-add-child" data-testid="admin-project-add-child" data-id="${node.id}" title="Add Child Node">+ Child</button>
            <button class="btn btn-secondary btn-sm btn-link-session" data-testid="admin-project-link-session" data-id="${node.id}" title="Link Session">+ Link</button>
            <button class="btn btn-secondary btn-sm btn-edit-node" data-testid="admin-project-edit" data-id="${node.id}" title="Edit Node">Edit</button>
            <button class="btn btn-danger btn-sm btn-delete-node" data-testid="admin-project-delete" data-id="${node.id}" title="Delete Node">Delete</button>
        </div>
    `;

    // Event listeners
    card.querySelector('.node-toggle').addEventListener('click', (e) => {
        const childrenDiv = nodeWrapper.querySelector('.node-children-wrapper');
        if (childrenDiv) {
            const isHidden = childrenDiv.classList.contains('is-hidden');
            childrenDiv.classList.toggle('is-hidden', !isHidden);
            e.target.textContent = isHidden ? '▼' : '▶';
        }
    });

    card.querySelector('.btn-open-desk').addEventListener('click', () => openProjectInDesk(node.id));
    card.querySelector('.btn-open-dict').addEventListener('click', () => openProjectInDict(node.id));
    card.querySelector('.btn-export-deck').addEventListener('click', () => exportProjectDeck(node.id, node.title));
    card.querySelector('.btn-add-child').addEventListener('click', () => openProjectModal(null, node.id));
    card.querySelector('.btn-link-session').addEventListener('click', () => openLinkSessionModal(node.id));
    card.querySelector('.btn-edit-node').addEventListener('click', () => openProjectModal(node));
    card.querySelector('.btn-delete-node').addEventListener('click', () => deleteProject(node.id, node.title));

    nodeWrapper.appendChild(card);

    // Children & Sessions wrapper
    const childrenWrapper = document.createElement('div');
    childrenWrapper.className = 'node-children-wrapper';

    // Render Linked Sessions
    if (node.sessions && node.sessions.length > 0) {
        const sessionList = document.createElement('div');
        sessionList.className = 'session-list';
        node.sessions.forEach((s, idx) => {
            sessionList.appendChild(createSessionElement(s, node.id, idx, node.sessions.length));
        });
        childrenWrapper.appendChild(sessionList);
    }

    // Render Child Projects
    if (node.children && node.children.length > 0) {
        const childContainer = document.createElement('div');
        childContainer.className = 'node-children';
        node.children.forEach(childNode => {
            childContainer.appendChild(createNodeElement(childNode));
        });
        childrenWrapper.appendChild(childContainer);
    }

    nodeWrapper.appendChild(childrenWrapper);
    return nodeWrapper;
}

function createSessionElement(session, projectId, index, total) {
    const item = document.createElement('div');
    item.className = 'session-item';
    item.setAttribute('data-zid', session.session_zid);
    item.setAttribute('data-testid', 'admin-linked-session');
    const selCount = session.selected_count || 0;
    item.innerHTML = `
        <div class="session-item-info">
            <span class="session-badge">${escapeHtml(session.session_zid)}</span>
            <span class="session-slug">${escapeHtml(session.slug || 'untitled')}</span>
            <span class="text-muted session-item-lang">(${escapeHtml(session.source_language || '')})</span>
            <span class="session-badge-selected text-muted" title="Selected Words">${selCount} sel</span>
        </div>
        <div class="session-actions">
            <button class="btn btn-icon btn-move-up" data-testid="admin-session-move-up" ${index === 0 ? 'disabled' : ''} title="Move Up">▲</button>
            <button class="btn btn-icon btn-move-down" data-testid="admin-session-move-down" ${index === total - 1 ? 'disabled' : ''} title="Move Down">▼</button>
            <button class="btn btn-icon btn-unlink" data-testid="admin-session-unlink" title="Unlink">Unlink</button>
        </div>
    `;

    item.querySelector('.btn-move-up').addEventListener('click', () => moveSessionOrder(projectId, index, -1));
    item.querySelector('.btn-move-down').addEventListener('click', () => moveSessionOrder(projectId, index, 1));
    item.querySelector('.btn-unlink').addEventListener('click', () => unlinkSession(projectId, session.session_zid));

    return item;
}

async function moveSessionOrder(projectId, currentIndex, delta) {
    const findNode = (nodes) => {
        for (const n of nodes) {
            if (n.id === projectId) return n;
            if (n.children) {
                const found = findNode(n.children);
                if (found) return found;
            }
        }
        return null;
    };

    const node = findNode(state.projectTree);
    if (!node || !node.sessions) return;

    const newIndex = currentIndex + delta;
    if (newIndex < 0 || newIndex >= node.sessions.length) return;

    const reorderedZids = node.sessions.map(s => s.session_zid);
    const temp = reorderedZids[currentIndex];
    reorderedZids[currentIndex] = reorderedZids[newIndex];
    reorderedZids[newIndex] = temp;

    try {
        await apiFetch('/api/v1/admin/projects/reorder', {
            method: 'POST',
            body: JSON.stringify({
                project_id: projectId,
                session_zids: reorderedZids
            })
        });
        showToast('Session order updated', 'success');
        _clearAdminMaterializeUncertain();
        loadProjectTree();
    } catch (e) {
        handleAdminActionError('Failed to reorder sessions', e);
    }
}

async function unlinkSession(projectId, sessionZid) {
    const ok = await showConfirmDialog(`Unlink session ${sessionZid} from this project?`, {
        title: 'Unlink Session',
        okLabel: 'Unlink'
    });
    if (!ok) return;
    try {
        await apiFetch('/api/v1/admin/projects/unlink', {
            method: 'POST',
            body: JSON.stringify({
                project_id: projectId,
                session_zid: sessionZid
            })
        });
        showToast('Session unlinked', 'success');
        _clearAdminMaterializeUncertain();
        loadProjectTree();
    } catch (e) {
        handleAdminActionError('Failed to unlink session', e);
    }
}

async function deleteProject(projectId, title) {
    const ok = await showConfirmDialog(`Move project "${title}" to Recycle Bin?`, {
        title: 'Delete Project',
        okLabel: 'Delete'
    });
    if (!ok) return;
    try {
        await apiFetch('/api/v1/admin/projects/delete', {
            method: 'POST',
            body: JSON.stringify({ project_id: projectId })
        });
        showToast(`Project moved to Recycle Bin`, 'success');
        _clearAdminMaterializeUncertain();
        loadProjectTree();
        loadTrash();
        loadSessionsExplorer();
    } catch (e) {
        handleAdminActionError('Failed to delete project', e);
    }
}

async function exportProjectDeck(projectId, title) {
    const key = String(projectId);
    if (!state.projectExportInFlight) state.projectExportInFlight = {};
    if (state.projectExportInFlight[key]) return;
    state.projectExportInFlight[key] = true;
    try {
        const res = await apiFetch('/api/v1/admin/projects/export-deck', {
            method: 'POST',
            body: JSON.stringify({ project_id: projectId })
        });
        const relocatedNote = (res && res.destination_mode === 'owner_contained' && res.destination_relocated === true)
            ? ' (saved in separate owner folder to preserve existing file)' : '';
        showToast(`Exported deck for "${title}" (${res.total_words || 0} words)${relocatedNote}.`, 'success');
    } catch (e) {
        if (!e || !e._toastShown) {
            showToast(`Failed to export deck: ${e && e.message ? e.message : 'Unknown error'}`, 'error');
        }
    } finally {
        delete state.projectExportInFlight[key];
    }
}

// ---------------------------------------------------------------------------
// 4. Modals (Project Create/Edit, Session Link & Confirmation)
// ---------------------------------------------------------------------------
let confirmModalResolver = null;
let confirmModalBatchGeneration = null;
const ADMIN_MEMBERSHIP_HEADER = 'X-Admin-Membership-Fingerprint';

async function copyInspectorText(viewer) {
    try {
        await navigator.clipboard.writeText(viewer.value);
        return;
    } catch (error) {
        viewer.select();
    }
    if (!document.execCommand('copy')) throw new Error('Clipboard copy was rejected');
}

function showConfirmDialog(message, options = {}) {
    const modal = document.getElementById('confirm-modal');
    const titleEl = document.getElementById('confirm-modal-title');
    const msgEl = document.getElementById('confirm-modal-message');
    const okBtn = document.getElementById('btn-confirm-ok');
    const cancelBtn = document.getElementById('btn-confirm-cancel');

    if (confirmModalResolver) {
        confirmModalBatchGeneration = null;
        confirmModalResolver(false);
        confirmModalResolver = null;
    }

    titleEl.textContent = options.title || 'Confirm Action';
    msgEl.textContent = message;
    okBtn.textContent = options.okLabel || 'Confirm';
    cancelBtn.textContent = options.cancelLabel || 'Cancel';

    if (options.isDanger === false) {
        okBtn.className = 'btn btn-primary';
    } else {
        okBtn.className = 'btn btn-danger';
    }

    confirmModalBatchGeneration = typeof options.batchGeneration === 'number' ? options.batchGeneration : null;
    modal.classList.remove('hidden');
    okBtn.focus();

    return new Promise((resolve) => {
        confirmModalResolver = (val) => {
            confirmModalBatchGeneration = null;
            modal.classList.add('hidden');
            confirmModalResolver = null;
            resolve(val);
        };
    });
}

function initModals() {
    const projectModal = document.getElementById('project-modal');
    const linkModal = document.getElementById('link-session-modal');
    const assignModal = document.getElementById('assign-project-modal');
    const confirmModal = document.getElementById('confirm-modal');

    document.getElementById('btn-new-root-project').addEventListener('click', () => openProjectModal());
    document.getElementById('btn-modal-close').addEventListener('click', () => projectModal.classList.add('hidden'));
    document.getElementById('btn-modal-cancel').addEventListener('click', () => projectModal.classList.add('hidden'));
    document.getElementById('btn-modal-save').addEventListener('click', saveProjectModal);

    document.getElementById('btn-link-modal-close').addEventListener('click', () => linkModal.classList.add('hidden'));
    document.getElementById('btn-link-modal-cancel').addEventListener('click', () => linkModal.classList.add('hidden'));
    document.getElementById('btn-link-modal-save').addEventListener('click', saveLinkSessionModal);

    const closeAssignModal = () => {
        if (state.sessionsExplorer.pendingBatchAction) {
            state.sessionsExplorer.pendingBatchAction = null;
        }
        assignModal.classList.add('hidden');
    };
    document.getElementById('btn-assign-modal-close').addEventListener('click', closeAssignModal);
    document.getElementById('btn-assign-modal-cancel').addEventListener('click', closeAssignModal);
    document.getElementById('btn-assign-modal-save').addEventListener('click', saveAssignProjectModal);

    // TSV Inspector Modal Events
    const tsvModal = document.getElementById('tsv-inspector-modal');
    if (tsvModal) {
        const dismissTsvModal = () => {
            cancelPendingTsvInspector();
            tsvModal.classList.add('hidden');
        };
        document.getElementById('btn-tsv-modal-close').addEventListener('click', dismissTsvModal);
        document.getElementById('btn-tsv-modal-dismiss').addEventListener('click', dismissTsvModal);
        document.getElementById('btn-tsv-copy').addEventListener('click', async () => {
            const copyBtn = document.getElementById('btn-tsv-copy');
            const viewer = document.getElementById('tsv-raw-viewer');
            if (!viewer || !viewer.value || viewer.dataset.tsvReady !== '1' || (copyBtn && copyBtn.disabled)) return;
            try {
                await copyInspectorText(viewer);
                showToast('TSV content copied to clipboard', 'success');
            } catch (err) {
                showToast(`Copy failed: ${err.message}`, 'error');
            }
        });
    }

    // Confirmation Modal Events
    const closeConfirm = (val) => {
        let resolvedVal = val;
        if (
            resolvedVal === true &&
            confirmModalBatchGeneration !== null &&
            (!isAdminExplorerReady() || state.sessionsExplorer.acceptedGeneration !== confirmModalBatchGeneration)
        ) {
            resolvedVal = false;
        }
        if (confirmModalResolver) {
            confirmModalResolver(resolvedVal);
        } else {
            confirmModalBatchGeneration = null;
            confirmModal.classList.add('hidden');
        }
    };

    document.getElementById('btn-confirm-modal-close').addEventListener('click', () => closeConfirm(false));
    document.getElementById('btn-confirm-cancel').addEventListener('click', () => closeConfirm(false));
    document.getElementById('btn-confirm-ok').addEventListener('click', () => closeConfirm(true));

    document.addEventListener('keydown', (e) => {
        if (confirmModal && !confirmModal.classList.contains('hidden')) {
            if (e.key === 'Escape') {
                e.preventDefault();
                closeConfirm(false);
            } else if (e.key === 'Enter') {
                const active = document.activeElement;
                const cancelFocused = active && (active.id === 'btn-confirm-cancel' || active.id === 'btn-confirm-modal-close');
                e.preventDefault();
                closeConfirm(!cancelFocused);
            }
        }
    });
}

function openProjectModal(node = null, parentId = null) {
    const modal = document.getElementById('project-modal');
    const titleEl = document.getElementById('modal-project-title');
    const idInput = document.getElementById('modal-project-id');
    const parentInput = document.getElementById('modal-parent-id');
    const titleInput = document.getElementById('project-title-input');
    const slugInput = document.getElementById('project-slug-input');
    const descInput = document.getElementById('project-desc-input');

    if (node) {
        titleEl.textContent = 'Edit Node';
        idInput.value = node.id;
        parentInput.value = node.parent_id || '';
        titleInput.value = node.title || '';
        slugInput.value = node.slug || '';
        descInput.value = node.description || '';
    } else {
        titleEl.textContent = parentId ? 'Create Child Node' : 'Create Root Node';
        idInput.value = '';
        parentInput.value = parentId || '';
        titleInput.value = '';
        slugInput.value = '';
        descInput.value = '';
    }

    modal.classList.remove('hidden');
    titleInput.focus();
}

async function saveProjectModal() {
    const id = document.getElementById('modal-project-id').value;
    const parentId = document.getElementById('modal-parent-id').value;
    const title = document.getElementById('project-title-input').value.trim();
    const slug = document.getElementById('project-slug-input').value.trim();
    const description = document.getElementById('project-desc-input').value.trim();

    if (!title) {
        showToast('Title is required', 'error');
        return;
    }

    try {
        if (id) {
            await apiFetch('/api/v1/admin/projects/update', {
                method: 'POST',
                body: JSON.stringify({
                    project_id: parseInt(id),
                    title,
                    slug: slug || undefined,
                    description
                })
            });
            showToast('Project updated', 'success');
        } else {
            await apiFetch('/api/v1/admin/projects', {
                method: 'POST',
                body: JSON.stringify({
                    title,
                    slug: slug || undefined,
                    parent_id: parentId ? parseInt(parentId) : null,
                    description
                })
            });
            showToast('Project created', 'success');
        }
        document.getElementById('project-modal').classList.add('hidden');
        _clearAdminMaterializeUncertain();
        loadProjectTree();
    } catch (e) {
        handleAdminActionError('Failed to save project', e);
    }
}

async function openLinkSessionModal(projectId) {
    const modal = document.getElementById('link-session-modal');
    document.getElementById('link-modal-project-id').value = projectId;
    const select = document.getElementById('link-session-select');
    populateSelectOptions(select, [{ value: '', label: 'Loading sessions...' }]);
    modal.classList.remove('hidden');

    try {
        const res = await apiFetch('/api/v1/admin/sessions?limit=200');
        const sessions = res.sessions || [];
        if (sessions.length === 0) {
            populateSelectOptions(select, [{ value: '', label: 'No sessions available' }]);
            return;
        }
        populateSelectOptions(
            select,
            sessions.map(s => ({
                value: s.zid,
                label: `${s.zid} - ${s.slug || 'Untitled'} (${s.source_language || ''})`
            }))
        );
    } catch (e) {
        populateSelectOptions(select, [{ value: '', label: 'Failed to load sessions' }]);
    }
}

async function saveLinkSessionModal() {
    const projectId = document.getElementById('link-modal-project-id').value;
    const sessionZid = document.getElementById('link-session-select').value;
    if (!sessionZid) {
        showToast('Select a session', 'error');
        return;
    }

    try {
        await apiFetch('/api/v1/admin/projects/link', {
            method: 'POST',
            body: JSON.stringify({
                project_id: parseInt(projectId),
                session_zid: sessionZid
            })
        });
        showToast('Session linked', 'success');
        document.getElementById('link-session-modal').classList.add('hidden');
        _clearAdminMaterializeUncertain();
        loadProjectTree();
        loadSessionsExplorer();
    } catch (e) {
        handleAdminActionError('Failed to link session', e);
    }
}

function flattenProjectTree(nodes, prefix = '') {
    let result = [];
    if (!nodes) return result;
    for (const node of nodes) {
        const label = prefix ? `${prefix} > ${node.title}` : node.title;
        result.push({ id: node.id, label: label, title: node.title });
        if (node.children && node.children.length > 0) {
            result = result.concat(flattenProjectTree(node.children, label));
        }
    }
    return result;
}

async function openAssignProjectModal(session) {
    const modal = document.getElementById('assign-project-modal');
    const modeInput = document.getElementById('assign-modal-mode');
    if (modeInput) modeInput.value = 'single';
    const titleEl = document.getElementById('assign-modal-title');
    if (titleEl) titleEl.textContent = 'Assign Session to Project';
    const labelEl = document.getElementById('assign-modal-session-label');
    if (labelEl) labelEl.textContent = 'Session';

    document.getElementById('assign-modal-session-zid').value = session.zid;

    const infoBox = document.getElementById('assign-modal-session-info');
    infoBox.innerHTML = `<strong>${escapeHtml(session.zid)}</strong> &bull; <span>${escapeHtml(session.slug || 'untitled')}</span> <span class="text-muted">(${escapeHtml(session.source_language || '')})</span>`;

    const select = document.getElementById('assign-project-select');
    populateSelectOptions(select, [{ value: '', label: 'Loading projects...' }]);
    modal.classList.remove('hidden');

    try {
        const res = await apiFetch('/api/v1/admin/projects');
        state.projectTree = res.projects || [];
        const flatProjects = flattenProjectTree(state.projectTree);
        if (flatProjects.length === 0) {
            populateSelectOptions(select, [{ value: '', label: 'No projects available - create a project first' }]);
            return;
        }
        populateSelectOptions(
            select,
            flatProjects.map(p => ({ value: p.id, label: p.label }))
        );
    } catch (e) {
        populateSelectOptions(select, [{ value: '', label: 'Failed to load projects' }]);
    }
}

async function openBatchAssignProjectModal() {
    const frozen = freezeAdminBatchAction('batch-link');
    if (!frozen) return;
    state.sessionsExplorer.pendingBatchAction = frozen;

    const modal = document.getElementById('assign-project-modal');
    const modeInput = document.getElementById('assign-modal-mode');
    if (modeInput) modeInput.value = 'batch';
    const titleEl = document.getElementById('assign-modal-title');
    if (titleEl) titleEl.textContent = `Assign ${frozen.count} Sessions to Project Node`;
    const labelEl = document.getElementById('assign-modal-session-label');
    if (labelEl) labelEl.textContent = 'Selected Sessions';

    const infoBox = document.getElementById('assign-modal-session-info');
    if (frozen.mode === 'all_matching') {
        infoBox.innerHTML = `<strong>All ${frozen.count} matching sessions</strong> across the library will be linked.`;
    } else {
        infoBox.innerHTML = `<strong>${frozen.count} selected session(s)</strong> will be linked in table order.`;
    }

    const select = document.getElementById('assign-project-select');
    populateSelectOptions(select, [{ value: '', label: 'Loading projects...' }]);
    modal.classList.remove('hidden');

    try {
        const res = await apiFetch('/api/v1/admin/projects');
        if (!isAdminBatchActionValid(frozen) || state.sessionsExplorer.pendingBatchAction !== frozen) return;
        state.projectTree = res.projects || [];
        const flatProjects = flattenProjectTree(state.projectTree);
        if (flatProjects.length === 0) {
            populateSelectOptions(select, [{ value: '', label: 'No projects available - create a project first' }]);
            return;
        }
        populateSelectOptions(
            select,
            flatProjects.map(p => ({ value: p.id, label: p.label }))
        );
    } catch (e) {
        if (state.sessionsExplorer.pendingBatchAction !== frozen) return;
        populateSelectOptions(select, [{ value: '', label: 'Failed to load projects' }]);
    }
}

function normalizeAdminSessionFilter(explorer) {
    const filter = {};
    const rawQuery = explorer && typeof explorer.query === 'string' ? explorer.query.trim() : '';
    if (rawQuery) {
        filter.query = rawQuery;
    }
    const rawLang = explorer && typeof explorer.language === 'string' ? explorer.language.trim() : '';
    if (rawLang && rawLang.toLowerCase() !== 'all') {
        filter.language = rawLang;
    }
    const rawAssigned = explorer && typeof explorer.assigned === 'string' ? explorer.assigned.trim().toLowerCase() : '';
    if (rawAssigned && rawAssigned !== 'all') {
        filter.assigned = rawAssigned;
    }
    return filter;
}

function adminSessionFilterKey(filter) {
    return JSON.stringify([filter.query || '', filter.language || '', filter.assigned || '']);
}

function isAdminExplorerReady() {
    const exp = state.sessionsExplorer;
    return (
        exp.status === 'ready' &&
        !sessionsSearchDebouncePending &&
        !exp.batchMutationInFlight &&
        exp.generation === exp.acceptedGeneration
    );
}

function _closeAdminBatchConfirmModal() {
    if (confirmModalBatchGeneration === null) return;
    const resolver = confirmModalResolver;
    confirmModalBatchGeneration = null;
    if (resolver) {
        resolver(false);
        return;
    }
    const confirmModal = document.getElementById('confirm-modal');
    if (confirmModal) confirmModal.classList.add('hidden');
}

function _closeAdminBatchAssignModal() {
    const assignModal = document.getElementById('assign-project-modal');
    const modeInput = document.getElementById('assign-modal-mode');
    if (assignModal && modeInput && modeInput.value === 'batch' && !assignModal.classList.contains('hidden')) {
        assignModal.classList.add('hidden');
    }
}

function invalidateAdminBatchModals() {
    state.sessionsExplorer.pendingBatchAction = null;
    _closeAdminBatchConfirmModal();
    _closeAdminBatchAssignModal();
}

function _hideAdminElementById(id) {
    const el = document.getElementById(id);
    if (el) el.classList.add('hidden');
}

function _resetAdminMasterCheckbox() {
    const masterCheckbox = document.getElementById('master-sessions-checkbox');
    if (!masterCheckbox) return;
    masterCheckbox.checked = false;
    masterCheckbox.indeterminate = false;
}

function _disableAdminPaginationButtons() {
    const prevBtn = document.getElementById('btn-sessions-prev');
    const nextBtn = document.getElementById('btn-sessions-next');
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
}

function _applyAdminUnreadyFence() {
    _hideAdminElementById('master-dropdown-menu');
    const dropdownToggle = document.getElementById('btn-master-dropdown-toggle');
    if (dropdownToggle) dropdownToggle.setAttribute('aria-expanded', 'false');
    _hideAdminElementById('sessions-batch-toolbar');
    _hideAdminElementById('sessions-selection-banner');
    _resetAdminMasterCheckbox();
    _disableAdminPaginationButtons();
}

function applyAdminSelectionFence(ready) {
    const controlIds = [
        'master-sessions-checkbox',
        'btn-master-dropdown-toggle',
        'btn-select-all-matching',
        'btn-batch-assign-sessions',
        'btn-batch-delete-sessions',
        'btn-batch-clear-selection',
    ];
    for (const id of controlIds) {
        const el = document.getElementById(id);
        if (!el) continue;
        el.disabled = !ready;
        el.setAttribute('aria-disabled', ready ? 'false' : 'true');
    }
    if (!ready) _applyAdminUnreadyFence();
}

function beginAdminExplorerTransition(clearSelection) {
    if (sessionsExplorerAbort) {
        sessionsExplorerAbort.abort();
        sessionsExplorerAbort = null;
    }
    const reqSeq = ++sessionsExplorerSeq;
    const exp = state.sessionsExplorer;
    exp.generation = reqSeq;
    exp.status = 'loading';
    exp.loading = true;
    invalidateAdminBatchModals();
    if (clearSelection) {
        clearAllSelections();
    }
    updateSelectionUI();
    return reqSeq;
}

function renderAdminSessionsErrorState(tbody) {
    tbody.textContent = '';
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 9;
    td.className = 'empty-state';
    td.setAttribute('role', 'alert');
    td.setAttribute('data-testid', 'admin-sessions-error');

    const wrap = document.createElement('div');
    wrap.className = 'sessions-error-state';
    const msg = document.createElement('span');
    msg.textContent = 'Failed to load sessions.';
    const retryBtn = document.createElement('button');
    retryBtn.type = 'button';
    retryBtn.id = 'btn-retry-sessions';
    retryBtn.setAttribute('data-testid', 'admin-sessions-retry');
    retryBtn.className = 'btn btn-secondary btn-sm';
    retryBtn.textContent = 'Retry';
    retryBtn.addEventListener('click', () => loadSessionsExplorer(true));

    wrap.appendChild(msg);
    wrap.appendChild(retryBtn);
    td.appendChild(wrap);
    tr.appendChild(td);
    tbody.appendChild(tr);
}

function collectOrderedSelectedZids() {
    const sessions = state.sessionsExplorer.sessions || [];
    const seen = new Set();
    const ordered = [];
    const selSet = state.sessionsExplorer.selectedZids;
    sessions.forEach(s => {
        if (selSet.has(s.zid) && !seen.has(s.zid)) {
            seen.add(s.zid);
            ordered.push(s.zid);
        }
    });
    selSet.forEach(zid => {
        if (!seen.has(zid)) {
            seen.add(zid);
            ordered.push(zid);
        }
    });
    return ordered;
}

function _resolveAdminBatchTargetIds(exp) {
    const mode = exp.allMatching ? 'all_matching' : 'explicit';
    const sessionZids = mode === 'explicit' ? collectOrderedSelectedZids() : [];
    const excludedZids = mode === 'all_matching' ? Array.from(exp.excludedZids) : [];
    if (mode === 'explicit' && sessionZids.length === 0) return null;
    return { mode, sessionZids, excludedZids };
}

function freezeAdminBatchAction(actionKind) {
    if (!isAdminExplorerReady()) return null;
    const exp = state.sessionsExplorer;
    const count = getSelectedCount();
    if (count === 0) return null;
    const targets = _resolveAdminBatchTargetIds(exp);
    if (!targets) return null;
    const acceptedFilter = Object.assign({}, exp.acceptedFilter || {});
    return Object.freeze({
        action: actionKind,
        mode: targets.mode,
        filter: Object.freeze(acceptedFilter),
        sessionZids: Object.freeze(targets.sessionZids),
        excludedZids: Object.freeze(targets.excludedZids),
        count,
        generation: exp.acceptedGeneration,
        membershipFingerprint: exp.acceptedMembershipFingerprint || null,
    });
}

function isAdminBatchActionValid(frozen) {
    const exp = state.sessionsExplorer;
    return Boolean(
        frozen &&
        isAdminExplorerReady() &&
        exp.acceptedGeneration === frozen.generation &&
        (exp.acceptedMembershipFingerprint || null) === frozen.membershipFingerprint
    );
}

function buildAdminBatchPayloadFromFrozen(frozen, projectId = null) {
    const payload = {};
    if (projectId !== null && projectId !== undefined) {
        payload.project_id = projectId;
    }
    if (frozen.mode === 'all_matching') {
        payload.mode = 'all_matching';
        payload.filter = Object.assign({}, frozen.filter);
        payload.excluded_zids = Array.from(frozen.excludedZids);
        return payload;
    }
    payload.mode = 'explicit';
    payload.session_zids = Array.from(frozen.sessionZids);
    return payload;
}

function buildAdminBatchHeaders(frozen) {
    if (frozen && frozen.membershipFingerprint) {
        return { [ADMIN_MEMBERSHIP_HEADER]: frozen.membershipFingerprint };
    }
    return {};
}

async function saveAssignProjectModal() {
    const modeInput = document.getElementById('assign-modal-mode');
    const mode = modeInput ? modeInput.value : 'single';
    const projectId = document.getElementById('assign-project-select').value;
    const saveBtn = document.getElementById('btn-assign-modal-save');

    if (!projectId) {
        showToast('Please select a target project', 'error');
        return;
    }

    if (mode === 'batch') {
        const frozen = state.sessionsExplorer.pendingBatchAction;
        if (!isAdminBatchActionValid(frozen)) {
            invalidateAdminBatchModals();
            showToast('Selection changed; please review and confirm again.', 'error');
            return;
        }
        const payload = buildAdminBatchPayloadFromFrozen(frozen, parseInt(projectId, 10));
        if (payload.mode === 'explicit' && payload.session_zids.length === 0) return;

        state.sessionsExplorer.batchMutationInFlight = true;
        if (saveBtn) saveBtn.disabled = true;
        updateSelectionUI();
        let shouldReload = false;
        try {
            const res = await apiFetch('/api/v1/admin/projects/batch-link', {
                method: 'POST',
                headers: buildAdminBatchHeaders(frozen),
                body: JSON.stringify(payload)
            });

            showToast(`Assigned ${res.linked_count ?? 0} session(s) to project`, 'success');
            state.sessionsExplorer.pendingBatchAction = null;
            document.getElementById('assign-project-modal').classList.add('hidden');
            if (normalizeAdminSessionFilter(frozen.filter).assigned) {
                clearAllSelections();
            }
            shouldReload = true;
        } catch (e) {
            if (e && e.status === 409) {
                state.sessionsExplorer.pendingBatchAction = null;
                document.getElementById('assign-project-modal').classList.add('hidden');
                clearAllSelections();
                shouldReload = true;
            } else {
                handleAdminActionError('Failed to batch-assign sessions', e);
            }
        } finally {
            state.sessionsExplorer.batchMutationInFlight = false;
            if (saveBtn) saveBtn.disabled = false;
        }
        if (shouldReload) {
            _clearAdminMaterializeUncertain();
            await loadSessionsExplorer(true);
            loadProjectTree();
        } else {
            updateSelectionUI();
        }
        return;
    }

    const sessionZid = document.getElementById('assign-modal-session-zid').value;
    try {
        await apiFetch('/api/v1/admin/projects/link', {
            method: 'POST',
            body: JSON.stringify({
                project_id: parseInt(projectId),
                session_zid: sessionZid
            })
        });
        _clearAdminMaterializeUncertain();
        showToast('Session assigned to project', 'success');
        document.getElementById('assign-project-modal').classList.add('hidden');
        if (state.sessionsExplorer.acceptedFilter && state.sessionsExplorer.acceptedFilter.assigned === 'unassigned') {
            state.sessionsExplorer.selectedZids.delete(sessionZid);
            state.sessionsExplorer.excludedZids.delete(sessionZid);
            updateSelectionUI();
        }
        loadSessionsExplorer();
        loadProjectTree();
    } catch (e) {
        handleAdminActionError('Failed to assign session', e);
    }
}

// ---------------------------------------------------------------------------
// 5. Sessions Library Explorer
// ---------------------------------------------------------------------------
function initSessionsExplorer() {
    const searchInput = document.getElementById('sessions-search-input');
    const langFilter = document.getElementById('sessions-lang-filter');
    const assignFilter = document.getElementById('sessions-assign-filter');
    const prevBtn = document.getElementById('btn-sessions-prev');
    const nextBtn = document.getElementById('btn-sessions-next');

    const masterCheckbox = document.getElementById('master-sessions-checkbox');
    const dropdownToggle = document.getElementById('btn-master-dropdown-toggle');
    const dropdownMenu = document.getElementById('master-dropdown-menu');
    const bannerBtn = document.getElementById('btn-select-all-matching');
    const batchClearBtn = document.getElementById('btn-batch-clear-selection');
    const batchDeleteBtn = document.getElementById('btn-batch-delete-sessions');
    const batchAssignBtn = document.getElementById('btn-batch-assign-sessions');

    let debounceTimer = null;
    searchInput.addEventListener('input', () => {
        clearTimeout(debounceTimer);
        sessionsSearchDebouncePending = true;
        beginAdminExplorerTransition(true);
        debounceTimer = setTimeout(() => {
            sessionsSearchDebouncePending = false;
            state.sessionsExplorer.query = searchInput.value.trim();
            state.sessionsExplorer.page = 1;
            loadSessionsExplorer();
        }, 300);
    });

    langFilter.addEventListener('change', () => {
        if (debounceTimer) {
            clearTimeout(debounceTimer);
            debounceTimer = null;
            sessionsSearchDebouncePending = false;
            state.sessionsExplorer.query = searchInput.value.trim();
        }
        state.sessionsExplorer.language = langFilter.value;
        state.sessionsExplorer.page = 1;
        beginAdminExplorerTransition(true);
        loadSessionsExplorer();
    });

    assignFilter.addEventListener('change', () => {
        if (debounceTimer) {
            clearTimeout(debounceTimer);
            debounceTimer = null;
            sessionsSearchDebouncePending = false;
            state.sessionsExplorer.query = searchInput.value.trim();
        }
        state.sessionsExplorer.assigned = assignFilter.value;
        state.sessionsExplorer.page = 1;
        beginAdminExplorerTransition(true);
        loadSessionsExplorer();
    });

    prevBtn.addEventListener('click', () => {
        if (!isAdminExplorerReady()) return;
        if (state.sessionsExplorer.page > 1) {
            state.sessionsExplorer.page--;
            beginAdminExplorerTransition(false);
            loadSessionsExplorer();
        }
    });

    nextBtn.addEventListener('click', () => {
        if (!isAdminExplorerReady()) return;
        const totalPages = Math.ceil(state.sessionsExplorer.acceptedTotalCount / state.sessionsExplorer.pageSize) || 1;
        if (state.sessionsExplorer.page < totalPages) {
            state.sessionsExplorer.page++;
            beginAdminExplorerTransition(false);
            loadSessionsExplorer();
        }
    });

    // Master Checkbox and Dropdown Menu Listeners
    if (masterCheckbox) {
        masterCheckbox.addEventListener('change', () => {
            if (!isAdminExplorerReady()) return;
            if (masterCheckbox.checked) {
                const sessions = state.sessionsExplorer.sessions || [];
                sessions.forEach(s => setSessionSelected(s.zid, true));
            } else {
                clearAllSelections();
            }
            updateSelectionUI();
        });
    }

    if (dropdownToggle && dropdownMenu) {
        dropdownToggle.addEventListener('click', (e) => {
            e.stopPropagation();
            if (!isAdminExplorerReady()) return;
            const willOpen = dropdownMenu.classList.contains('hidden');
            dropdownMenu.classList.toggle('hidden', !willOpen);
            dropdownToggle.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
        });

        document.addEventListener('click', () => {
            dropdownMenu.classList.add('hidden');
            dropdownToggle.setAttribute('aria-expanded', 'false');
        });

        dropdownMenu.querySelectorAll('.dropdown-item').forEach(item => {
            item.addEventListener('click', (e) => {
                e.stopPropagation();
                dropdownMenu.classList.add('hidden');
                dropdownToggle.setAttribute('aria-expanded', 'false');
                if (!isAdminExplorerReady()) return;
                const selType = item.getAttribute('data-select');
                const sessions = state.sessionsExplorer.sessions || [];
                if (selType === 'all') {
                    sessions.forEach(s => setSessionSelected(s.zid, true));
                } else if (selType === 'none') {
                    clearAllSelections();
                } else if (selType === 'assigned') {
                    clearAllSelections();
                    sessions.filter(s => s.projects && s.projects.length > 0).forEach(s => setSessionSelected(s.zid, true));
                } else if (selType === 'unassigned') {
                    clearAllSelections();
                    sessions.filter(s => !s.projects || s.projects.length === 0).forEach(s => setSessionSelected(s.zid, true));
                }
                updateSelectionUI();
            });
        });
    }

    if (bannerBtn) {
        bannerBtn.addEventListener('click', () => {
            if (!isAdminExplorerReady()) return;
            if (state.sessionsExplorer.allMatching) {
                clearAllSelections();
            } else {
                state.sessionsExplorer.allMatching = true;
                state.sessionsExplorer.selectedZids.clear();
                state.sessionsExplorer.excludedZids.clear();
            }
            updateSelectionUI();
        });
    }

    if (batchClearBtn) {
        batchClearBtn.addEventListener('click', () => {
            if (!isAdminExplorerReady()) return;
            clearAllSelections();
            updateSelectionUI();
        });
    }

    if (batchDeleteBtn) {
        batchDeleteBtn.addEventListener('click', deleteBatchSelectedSessions);
    }

    if (batchAssignBtn) {
        batchAssignBtn.addEventListener('click', openBatchAssignProjectModal);
    }

    // Drag and Drop TSV Ingestion
    const dropZone = document.getElementById('sessions-drop-zone');
    const fileInput = document.getElementById('tsv-file-input');
    const browseBtn = document.getElementById('btn-browse-tsv');

    if (dropZone && fileInput) {
        if (browseBtn) {
            browseBtn.addEventListener('click', () => fileInput.click());
        }

        fileInput.addEventListener('change', () => {
            if (fileInput.files && fileInput.files.length > 0) {
                handleTsvFileUpload(Array.from(fileInput.files));
                fileInput.value = '';
            }
        });

        dropZone.addEventListener('dragover', (e) => {
            e.preventDefault();
            dropZone.classList.add('dragover');
        });

        ['dragleave', 'dragend'].forEach(evt => {
            dropZone.addEventListener(evt, () => dropZone.classList.remove('dragover'));
        });

        dropZone.addEventListener('drop', (e) => {
            e.preventDefault();
            dropZone.classList.remove('dragover');
            if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
                handleTsvFileUpload(Array.from(e.dataTransfer.files));
            }
        });
    }
}

function isSessionSelected(zid) {
    if (state.sessionsExplorer.allMatching) {
        return !state.sessionsExplorer.excludedZids.has(zid);
    }
    return state.sessionsExplorer.selectedZids.has(zid);
}

function getSelectedCount() {
    const exp = state.sessionsExplorer;
    if (exp.allMatching) {
        return Math.max(0, exp.acceptedTotalCount - exp.excludedZids.size);
    }
    return exp.selectedZids.size;
}

function clearAllSelections() {
    state.sessionsExplorer.selectedZids.clear();
    state.sessionsExplorer.allMatching = false;
    state.sessionsExplorer.excludedZids.clear();
    state.sessionsExplorer.lastClickedIndex = null;
}

function setSessionSelected(zid, selected) {
    if (state.sessionsExplorer.allMatching) {
        if (selected) {
            state.sessionsExplorer.excludedZids.delete(zid);
        } else {
            state.sessionsExplorer.excludedZids.add(zid);
        }
    } else {
        if (selected) {
            state.sessionsExplorer.selectedZids.add(zid);
        } else {
            state.sessionsExplorer.selectedZids.delete(zid);
        }
    }
}

function handleRowCheckboxClick(zid, index, isShift) {
    if (!isAdminExplorerReady()) return;
    const curSelected = isSessionSelected(zid);
    const targetState = !curSelected;

    if (isShift && state.sessionsExplorer.lastClickedIndex !== null) {
        const start = Math.min(state.sessionsExplorer.lastClickedIndex, index);
        const end = Math.max(state.sessionsExplorer.lastClickedIndex, index);
        for (let i = start; i <= end; i++) {
            const s = state.sessionsExplorer.sessions[i];
            if (s) {
                setSessionSelected(s.zid, targetState);
            }
        }
    } else {
        setSessionSelected(zid, targetState);
    }

    state.sessionsExplorer.lastClickedIndex = index;
    updateSelectionUI();
}

function updateSelectionUI() {
    const ready = isAdminExplorerReady();
    applyAdminSelectionFence(ready);
    if (!ready) {
        return;
    }

    const exp = state.sessionsExplorer;
    const sessions = exp.sessions || [];
    const masterCheckbox = document.getElementById('master-sessions-checkbox');
    const batchToolbar = document.getElementById('sessions-batch-toolbar');
    const selectedCountBadge = document.getElementById('sessions-selected-count');
    const selectionBanner = document.getElementById('sessions-selection-banner');
    const bannerText = document.getElementById('selection-banner-text');
    const bannerBtn = document.getElementById('btn-select-all-matching');

    let pageSelectedCount = 0;
    const rows = document.querySelectorAll('#sessions-table-body tr');

    rows.forEach(tr => {
        const zid = tr.getAttribute('data-zid');
        if (!zid) return;
        const chk = tr.querySelector('.session-row-checkbox');
        const isSelected = isSessionSelected(zid);
        if (chk) chk.checked = isSelected;
        tr.classList.toggle('row-selected', isSelected);
        if (isSelected) pageSelectedCount++;
    });

    // Master Checkbox state
    if (masterCheckbox) {
        if (sessions.length > 0 && pageSelectedCount === sessions.length) {
            masterCheckbox.checked = true;
            masterCheckbox.indeterminate = false;
        } else if (pageSelectedCount > 0) {
            masterCheckbox.checked = false;
            masterCheckbox.indeterminate = true;
        } else {
            masterCheckbox.checked = false;
            masterCheckbox.indeterminate = false;
        }
    }

    // Batch Toolbar state
    const totalSelected = getSelectedCount();
    if (batchToolbar && selectedCountBadge) {
        if (totalSelected > 0) {
            batchToolbar.classList.remove('hidden');
            selectedCountBadge.textContent = `${totalSelected} selected`;
        } else {
            batchToolbar.classList.add('hidden');
        }
    }

    // Cross-page Banner state
    if (selectionBanner && bannerText && bannerBtn) {
        if (exp.allMatching) {
            selectionBanner.classList.remove('hidden');
            bannerText.textContent = `All ${totalSelected} matching sessions in library are selected.`;
            bannerBtn.textContent = 'Clear selection';
        } else if (sessions.length > 0 && pageSelectedCount === sessions.length && exp.acceptedTotalCount > sessions.length) {
            selectionBanner.classList.remove('hidden');
            bannerText.textContent = `All ${sessions.length} sessions on this page are selected.`;
            bannerBtn.textContent = `Select all ${exp.acceptedTotalCount} sessions in library`;
        } else {
            selectionBanner.classList.add('hidden');
        }
    }
}

async function deleteBatchSelectedSessions() {
    const frozen = freezeAdminBatchAction('batch-delete');
    if (!frozen) return;
    state.sessionsExplorer.pendingBatchAction = frozen;

    const ok = await showConfirmDialog(`Move ${frozen.count} session(s) to Recycle Bin?`, {
        title: 'Batch Delete Sessions',
        okLabel: `Delete (${frozen.count})`,
        batchGeneration: frozen.generation,
    });
    if (!ok) {
        if (state.sessionsExplorer.pendingBatchAction === frozen) {
            state.sessionsExplorer.pendingBatchAction = null;
        }
        return;
    }
    if (!isAdminBatchActionValid(frozen) || state.sessionsExplorer.pendingBatchAction !== frozen) {
        invalidateAdminBatchModals();
        showToast('Selection changed; please review and confirm again.', 'error');
        return;
    }

    const confirmedPayload = buildAdminBatchPayloadFromFrozen(frozen);
    state.sessionsExplorer.batchMutationInFlight = true;
    updateSelectionUI();
    let shouldReload = false;
    let deletedOk = false;
    try {
        const res = await apiFetch('/api/v1/admin/sessions/batch-delete', {
            method: 'POST',
            headers: buildAdminBatchHeaders(frozen),
            body: JSON.stringify(confirmedPayload)
        });

        showToast(`Moved ${res.deleted_count ?? 0} session(s) to Recycle Bin`, 'success');
        state.sessionsExplorer.pendingBatchAction = null;
        clearAllSelections();
        deletedOk = true;
        shouldReload = true;
    } catch (e) {
        if (e && e.status === 409) {
            state.sessionsExplorer.pendingBatchAction = null;
            clearAllSelections();
            shouldReload = true;
        } else {
            handleAdminActionError('Failed to delete selected sessions', e);
        }
    } finally {
        state.sessionsExplorer.batchMutationInFlight = false;
    }
    if (shouldReload) {
        _clearAdminMaterializeUncertain();
        loadSessionsExplorer(true);
        if (deletedOk) {
            loadTrash();
            loadProjectTree();
        }
    } else {
        updateSelectionUI();
    }
}

async function decodeUploadedTsvStrictUtf8(file) {
    const buffer = await file.arrayBuffer();
    const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
    try {
        return decoder.decode(buffer);
    } catch (_decodeErr) {
        const err = new Error('Invalid UTF-8 byte sequence (rejected before upload)');
        err.isUtf8Error = true;
        throw err;
    }
}

async function uploadImportedTsvFile(text, fname) {
    const jsonBody = JSON.stringify({
        tsv_content: text,
        filename: fname
    });
    const jsonBytes = new TextEncoder().encode(jsonBody).length;
    if (jsonBytes <= MAX_ADMIN_IMPORT_TSV_BYTES) {
        return apiFetch('/api/v1/sessions/import-tsv', {
            method: 'POST',
            body: jsonBody
        });
    }
    return apiFetch(`/api/v1/sessions/import-tsv?filename=${encodeURIComponent(fname)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'text/tab-separated-values; charset=utf-8' },
        body: text
    });
}

function _filterNonEmptyStrings(items) {
    if (!Array.isArray(items)) return [];
    return items.filter((entry) => typeof entry === 'string' && entry.trim() !== '');
}

function _formatAmbiguousLegacyHeaders(ambiguous) {
    const preview = ambiguous.slice(0, 6).join(', ');
    if (ambiguous.length > 6) {
        return `${preview} (+${ambiguous.length - 6} more)`;
    }
    return preview;
}

function _isExactTransferQuality(quality) {
    return quality === 'exact_v3' || quality === 'exact_v4';
}

function formatTsvImportDiagnostics(res) {
    const quality = typeof res.transfer_quality === 'string' ? res.transfer_quality.trim() : '';
    const ambiguous = _filterNonEmptyStrings(res.ambiguous_legacy_headers);
    const warnings = _filterNonEmptyStrings(res.warnings);
    const notes = [];
    if (quality && !_isExactTransferQuality(quality)) {
        notes.push(`transfer_quality=${quality}`);
    }
    if (ambiguous.length > 0) {
        notes.push(`ambiguous_legacy_headers=${_formatAmbiguousLegacyHeaders(ambiguous)}`);
    }
    if (warnings.length > 0) {
        notes.push(`warnings=${warnings.join(' | ')}`);
    }
    return { quality, ambiguous, warnings, summaryText: notes.join('; ') };
}

function renderTsvImportBatchStatus(statusDiv, results, counts) {
    statusDiv.textContent = '';
    const { successCount, conflictCount, errorCount } = counts;
    const failedCount = conflictCount + errorCount;

    const summary = document.createElement('div');
    summary.className = 'drop-zone-summary';
    summary.setAttribute('data-testid', 'admin-import-summary');
    if (failedCount === 0) {
        summary.textContent = `Successfully imported ${successCount} session(s).`;
    } else if (conflictCount > 0) {
        summary.textContent = `Import finished: ${successCount} succeeded, ${failedCount} failed (${conflictCount} conflict(s), ${errorCount} error(s)).`;
    } else {
        summary.textContent = `Import finished: ${successCount} succeeded, ${failedCount} failed.`;
    }
    statusDiv.appendChild(summary);

    if (results.length > 0) {
        const list = document.createElement('ul');
        list.className = 'drop-zone-result-list';
        for (const item of results) {
            const li = document.createElement('li');
            li.className = `drop-zone-result-item is-${item.outcome}`;
            li.setAttribute('data-testid', 'admin-import-result');
            li.setAttribute('data-outcome', item.outcome);
            li.setAttribute('data-filename', item.filename);
            if (item.overviewMode) {
                li.setAttribute('data-overview-mode', item.overviewMode);
            }
            if (item.transferQuality) {
                li.setAttribute('data-transfer-quality', item.transferQuality);
            }
            const mainSpan = document.createElement('span');
            mainSpan.textContent = `${item.filename}: ${item.detail}`;
            li.appendChild(mainSpan);
            if (item.diagnosticsText) {
                const diagDiv = document.createElement('div');
                diagDiv.className = 'drop-zone-result-diagnostics';
                diagDiv.setAttribute('data-testid', 'admin-import-diagnostics');
                diagDiv.textContent = item.diagnosticsText;
                li.appendChild(diagDiv);
            }
            list.appendChild(li);
        }
        statusDiv.appendChild(list);
    }
}

async function handleTsvFileUpload(files) {
    const statusDiv = document.getElementById('drop-zone-status');
    if (!files || files.length === 0) return;

    statusDiv.classList.remove('hidden', 'error');
    statusDiv.textContent = `Uploading ${files.length} file(s)...`;

    let successCount = 0;
    let conflictCount = 0;
    let errorCount = 0;
    const results = [];

    for (const file of files) {
        const fname = file && file.name ? file.name : 'unnamed.tsv';
        try {
            const text = await decodeUploadedTsvStrictUtf8(file);
            const res = await uploadImportedTsvFile(text, fname);
            successCount++;
            const createdZid = res.session_zid || fname;
            const inferredSuffix = res.identity_inferred ? '; legacy inferred coordinates' : '';
            const overviewNotice = res.overview_selections_available === false
                ? '; Overview selection history unavailable in legacy TSV'
                : '';
            const diag = formatTsvImportDiagnostics(res);
            const detail = `Imported ${createdZid} (${res.sentences_count} sent, ${res.words_count} words${inferredSuffix}${overviewNotice})`;
            results.push({
                filename: fname,
                outcome: 'imported',
                detail,
                overviewMode: res.overview_selections_mode || '',
                transferQuality: diag.quality,
                diagnosticsText: diag.summaryText,
            });
            showToast(`Ingested session ${createdZid} (${res.sentences_count} sent, ${res.words_count} words)`, 'success');
        } catch (err) {
            const isConflict = Boolean(err && err.status === 409);
            const reason = err && err.message ? err.message : 'Unknown error';
            if (isConflict) {
                conflictCount++;
                results.push({ filename: fname, outcome: 'conflict', detail: reason });
            } else {
                errorCount++;
                results.push({ filename: fname, outcome: 'error', detail: reason });
            }
            if (!err || !err._toastShown) {
                showToast(`Failed to import ${fname}: ${reason}`, 'error');
            }
        }
    }

    const failedCount = conflictCount + errorCount;
    if (failedCount > 0) {
        statusDiv.classList.add('error');
    }
    renderTsvImportBatchStatus(statusDiv, results, { successCount, conflictCount, errorCount });

    if (successCount > 0) {
        loadSessionsExplorer(true);
        loadTelemetry();
    }
}

const MAX_DESK_TSV_ROW_COUNT = 200000;
const DESK_TSV_ROW_COUNT_RE = /^(?:0|[1-9]\d*)$/;

function parseDeskTsvRowCountHeader(rawValue) {
    if (typeof rawValue !== 'string') return null;
    if (!DESK_TSV_ROW_COUNT_RE.test(rawValue)) return null;
    const parsed = Number(rawValue);
    if (!Number.isSafeInteger(parsed) || parsed < 0 || parsed > MAX_DESK_TSV_ROW_COUNT) {
        return null;
    }
    return parsed;
}

function setTsvInspectorStats(statsEl, stateKind, text, rowCountValue = '') {
    statsEl.textContent = text;
    statsEl.dataset.rowCountState = stateKind;
    statsEl.dataset.rowCount = rowCountValue;
}

let tsvInspectorSeq = 0;
let tsvInspectorAbort = null;
let sessionsExplorerSeq = 0;
let sessionsExplorerAbort = null;
let sessionsSearchDebouncePending = false;

function setTsvInspectorCopyReady(copyBtn, viewer, ready) {
    if (viewer) {
        viewer.dataset.tsvReady = ready ? '1' : '0';
    }
    if (copyBtn) {
        copyBtn.disabled = !ready;
        copyBtn.setAttribute('aria-disabled', ready ? 'false' : 'true');
    }
}

function cancelPendingTsvInspector() {
    tsvInspectorSeq += 1;
    if (tsvInspectorAbort) {
        tsvInspectorAbort.abort();
        tsvInspectorAbort = null;
    }
    setTsvInspectorCopyReady(
        document.getElementById('btn-tsv-copy'),
        document.getElementById('tsv-raw-viewer'),
        false,
    );
}

function isStaleOrAborted(reqSeq, currentSeq, controller, err) {
    if (reqSeq !== currentSeq) return true;
    if (controller && controller.signal && controller.signal.aborted) return true;
    return Boolean(err && err.name === 'AbortError');
}

async function openTsvInspectorModal(session) {
    cancelPendingTsvInspector();
    const reqSeq = tsvInspectorSeq;
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    tsvInspectorAbort = controller;

    const modal = document.getElementById('tsv-inspector-modal');
    const titleEl = document.getElementById('tsv-modal-title');
    const statsEl = document.getElementById('tsv-modal-stats');
    const viewer = document.getElementById('tsv-raw-viewer');
    const downloadBtn = document.getElementById('btn-tsv-download');
    const copyBtn = document.getElementById('btn-tsv-copy');

    titleEl.textContent = `Session TSV: ${session.zid} - ${session.slug || 'untitled'}`;
    setTsvInspectorStats(statsEl, 'loading', 'Streaming dynamic TSV from SQLite...');
    setTsvInspectorCopyReady(copyBtn, viewer, false);
    viewer.value = 'Loading TSV...';
    modal.classList.remove('hidden');

    const tsvEndpoint = `/api/v1/sessions/${encodeURIComponent(session.zid)}/tsv`;
    const slugPart = session.slug ? `-${session.slug}` : '';
    const langPart = (session.source_language || session.source_lang) ? `.${session.source_language || session.source_lang}` : '';
    const rawFilename = `${session.zid}${slugPart}${langPart}.tsv`;
    const tsvFilename = rawFilename.replace(/[\\/:*?"<>|\r\n]+/g, '_');
    let resolvedTsvFilename = tsvFilename;
    downloadBtn.setAttribute('href', '#download-tsv');
    downloadBtn.setAttribute('download', resolvedTsvFilename);
    let loadedTsvBytes = null;
    const canDownload = () => !isStaleOrAborted(reqSeq, tsvInspectorSeq, controller, null);
    downloadBtn.onclick = async (e) => {
        e.preventDefault();
        if (!canDownload()) return;
        try {
            if (loadedTsvBytes !== null) {
                if (loadedTsvBytes.byteLength > MAX_ADMIN_DOWNLOAD_BYTES) {
                    throw new Error('TSV download exceeds maximum allowed size');
                }
                const blob = new Blob([loadedTsvBytes], { type: 'text/tab-separated-values;charset=utf-8' });
                triggerBlobDownload(blob, resolvedTsvFilename);
            } else {
                await downloadAuthenticatedBlob(tsvEndpoint, tsvFilename, MAX_ADMIN_DOWNLOAD_BYTES, {
                    signal: controller ? controller.signal : undefined,
                    shouldContinue: canDownload,
                });
            }
        } catch (dlErr) {
            if (isStaleOrAborted(reqSeq, tsvInspectorSeq, controller, dlErr)) return;
            showToast(`Failed to download TSV: ${dlErr.message}`, 'error');
        }
    };

    try {
        const headers = {};
        if (state.token) {
            headers['X-API-Token'] = state.token;
        }
        const fetchOpts = controller ? { headers, signal: controller.signal } : { headers };
        const resp = await fetch(tsvEndpoint, fetchOpts);
        if (isStaleOrAborted(reqSeq, tsvInspectorSeq, controller, null)) return;
        if (!resp.ok) {
            const errMsg = await parseResponseErrorMessage(resp);
            throw new Error(`Failed to fetch TSV: ${errMsg}`);
        }
        const contentLenHeader = resp.headers.get('Content-Length');
        if (contentLenHeader !== null && Number(contentLenHeader) > MAX_ADMIN_DOWNLOAD_BYTES) {
            throw new Error(`TSV exceeds maximum allowed size (${Math.round(MAX_ADMIN_DOWNLOAD_BYTES / (1024 * 1024))} MB)`);
        }
        const rawBuf = await resp.arrayBuffer();
        if (isStaleOrAborted(reqSeq, tsvInspectorSeq, controller, null)) return;
        const rawBytes = new Uint8Array(rawBuf);
        if (rawBytes.byteLength > MAX_ADMIN_DOWNLOAD_BYTES) {
            throw new Error(`TSV exceeds maximum allowed size (${Math.round(MAX_ADMIN_DOWNLOAD_BYTES / (1024 * 1024))} MB)`);
        }
        const text = new TextDecoder('utf-8', { fatal: true }).decode(rawBytes);
        if (isStaleOrAborted(reqSeq, tsvInspectorSeq, controller, null)) return;

        resolvedTsvFilename = resolveDownloadFilename(resp, tsvFilename);
        downloadBtn.setAttribute('download', resolvedTsvFilename);
        const logicalRowCount = parseDeskTsvRowCountHeader(resp.headers.get('X-Desk-TSV-Row-Count'));
        const sizeKb = (rawBytes.byteLength / 1024).toFixed(1);
        loadedTsvBytes = rawBytes;
        viewer.value = text;
        setTsvInspectorCopyReady(copyBtn, viewer, true);
        if (logicalRowCount !== null) {
            setTsvInspectorStats(
                statsEl,
                'verified',
                `${logicalRowCount} rows | ${sizeKb} KB | UTF-8`,
                String(logicalRowCount),
            );
        } else {
            setTsvInspectorStats(
                statsEl,
                'unavailable',
                `Row count unavailable | ${sizeKb} KB | UTF-8`,
                '',
            );
        }
    } catch (err) {
        if (isStaleOrAborted(reqSeq, tsvInspectorSeq, controller, err)) return;
        setTsvInspectorCopyReady(copyBtn, viewer, false);
        viewer.value = `Error loading TSV: ${err.message}`;
        setTsvInspectorStats(statsEl, 'error', 'Error loading TSV');
        showToast(err.message, 'error');
    } finally {
        if (tsvInspectorAbort === controller) tsvInspectorAbort = null;
    }
}

async function loadSessionsExplorer(force = false) {
    const exp = state.sessionsExplorer;
    const { page, pageSize } = exp;
    const requestedFilter = normalizeAdminSessionFilter(exp);
    const requestedKey = adminSessionFilterKey(requestedFilter);
    const prevAcceptedFilterKey = exp.acceptedFilterKey;
    const prevAcceptedFingerprint = exp.acceptedMembershipFingerprint;
    const reqSeq = beginAdminExplorerTransition(requestedKey !== prevAcceptedFilterKey);
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    sessionsExplorerAbort = controller;

    const tbody = document.getElementById('sessions-table-body');
    const prevBtn = document.getElementById('btn-sessions-prev');
    const nextBtn = document.getElementById('btn-sessions-next');
    const pageInfo = document.getElementById('sessions-page-info');
    const totalInfo = document.getElementById('sessions-total-info');
    const offset = (page - 1) * pageSize;

    const params = new URLSearchParams();
    params.set('limit', pageSize);
    params.set('offset', offset);
    if (requestedFilter.query) params.set('query', requestedFilter.query);
    if (requestedFilter.language) params.set('language', requestedFilter.language);
    if (requestedFilter.assigned) params.set('assigned', requestedFilter.assigned);

    try {
        tbody.innerHTML = '<tr><td colspan="9" class="loading-spinner">Loading sessions library...</td></tr>';
        if (pageInfo) pageInfo.textContent = 'Loading...';
        if (totalInfo) totalInfo.textContent = 'Total: loading...';
        const fetchOpts = controller ? { signal: controller.signal } : {};
        const res = await apiFetch(`/api/v1/admin/sessions?${params.toString()}`, fetchOpts);
        if (isStaleOrAborted(reqSeq, sessionsExplorerSeq, controller, null)) return;
        const currentKey = adminSessionFilterKey(normalizeAdminSessionFilter(exp));
        if (sessionsSearchDebouncePending || currentKey !== requestedKey || exp.page !== page) {
            return;
        }

        const totalCount = res.total_count || 0;
        const totalPages = Math.max(1, Math.ceil(totalCount / pageSize));
        if (page > totalPages) {
            exp.page = totalPages;
            if (sessionsExplorerAbort === controller) sessionsExplorerAbort = null;
            return loadSessionsExplorer(force);
        }

        const incomingFp = (typeof res.membership_fingerprint === 'string' && res.membership_fingerprint)
            ? res.membership_fingerprint
            : null;
        if (requestedKey !== prevAcceptedFilterKey) {
            clearAllSelections();
        } else if (prevAcceptedFingerprint && incomingFp && incomingFp !== prevAcceptedFingerprint && getSelectedCount() > 0) {
            clearAllSelections();
            showToast('Library membership changed; selection was cleared.', 'info');
        }

        exp.sessions = res.sessions || [];
        exp.totalCount = totalCount;
        exp.acceptedFilter = Object.assign({}, requestedFilter);
        exp.acceptedFilterKey = requestedKey;
        exp.acceptedTotalCount = totalCount;
        exp.acceptedPage = page;
        exp.acceptedGeneration = reqSeq;
        exp.acceptedMembershipFingerprint = incomingFp;
        exp.loading = false;
        exp.status = 'ready';

        renderSessionsExplorerTable(exp.sessions);

        pageInfo.textContent = `Page ${page} of ${totalPages}`;
        totalInfo.textContent = `Total: ${exp.acceptedTotalCount} sessions`;
        prevBtn.disabled = page <= 1;
        nextBtn.disabled = page >= totalPages;
    } catch (e) {
        if (isStaleOrAborted(reqSeq, sessionsExplorerSeq, controller, e)) return;
        exp.sessions = [];
        exp.totalCount = 0;
        exp.acceptedTotalCount = 0;
        exp.acceptedMembershipFingerprint = null;
        exp.loading = false;
        exp.status = 'failed';
        clearAllSelections();
        invalidateAdminBatchModals();
        renderAdminSessionsErrorState(tbody);
        if (pageInfo) pageInfo.textContent = 'Page --';
        if (totalInfo) totalInfo.textContent = 'Total: unavailable';
        updateSelectionUI();
    } finally {
        if (sessionsExplorerAbort === controller) sessionsExplorerAbort = null;
    }
}

function renderSessionsExplorerTable(sessions) {
    const exp = state.sessionsExplorer;
    if (exp.status === 'ready' && exp.acceptedGeneration === 0 && exp.generation === 0) {
        const currentFilter = normalizeAdminSessionFilter(exp);
        exp.acceptedFilter = currentFilter;
        exp.acceptedFilterKey = adminSessionFilterKey(currentFilter);
        exp.acceptedTotalCount = exp.totalCount || 0;
        exp.acceptedPage = exp.page || 1;
    }
    const tbody = document.getElementById('sessions-table-body');
    if (!sessions || sessions.length === 0) {
        tbody.innerHTML = '<tr><td colspan="9" class="empty-state">No matching sessions found.</td></tr>';
        updateSelectionUI();
        return;
    }

    tbody.innerHTML = '';
    sessions.forEach((s, idx) => {
        const tr = document.createElement('tr');
        tr.setAttribute('data-zid', s.zid);
        tr.setAttribute('data-index', idx);
        tr.setAttribute('data-testid', 'admin-session-row');

        // Projects badge
        let projectsHtml = '<span class="text-dim">—</span>';
        if (s.projects && s.projects.length > 0) {
            projectsHtml = s.projects.map(p =>
                `<span class="project-tag" title="Project ID: ${p.id}">${escapeHtml(p.title)}</span>`
            ).join(' ');
        }

        // Preview snippet
        const rawPreview = s.source_raw_text ? (s.source_raw_text.length > 70 ? s.source_raw_text.substring(0, 70) + '...' : s.source_raw_text) : '';
        const slugDisplay = s.slug || 'untitled';

        tr.innerHTML = `
            <td class="td-checkbox">
                <input type="checkbox" class="session-row-checkbox" data-testid="admin-session-checkbox" aria-label="Select session ${escapeHtml(s.zid)}" data-zid="${escapeHtml(s.zid)}" data-index="${idx}" />
            </td>
            <td><code class="session-badge">${escapeHtml(s.zid)}</code></td>
            <td>
                <div class="session-cell-slug"><strong>${escapeHtml(slugDisplay)}</strong></div>
                ${rawPreview ? `<div class="session-cell-preview text-muted">${escapeHtml(rawPreview)}</div>` : ''}
            </td>
            <td><span class="lang-tag">${escapeHtml(s.source_language || '—')}</span></td>
            <td>${s.sentence_count ?? 0}</td>
            <td>${s.word_count ?? s.token_count ?? 0}</td>
            <td>${s.selected_count ? `<span class="badge badge-warning">${s.selected_count}</span>` : '<span class="text-dim">0</span>'}</td>
            <td>${projectsHtml}</td>
            <td>
                <div class="table-actions">
                    <button class="btn btn-secondary btn-sm btn-view-tsv" data-testid="admin-session-tsv" title="View & Download TSV">TSV</button>
                    <button class="btn btn-secondary btn-sm btn-assign-proj" data-testid="admin-session-assign" title="Assign to Node">+ Assign</button>
                    <button class="btn btn-secondary btn-sm btn-open-desk" data-testid="admin-session-open-desk" title="Open Desk View">Desk</button>
                    <button class="btn btn-secondary btn-sm btn-open-dict" data-testid="admin-session-open-dict" title="Open Dict View">Dict</button>
                    <button class="btn btn-danger btn-sm btn-delete-sess" data-testid="admin-session-delete" title="Delete Session">Del</button>
                </div>
            </td>
        `;

        const chk = tr.querySelector('.session-row-checkbox');
        chk.addEventListener('click', (e) => {
            e.stopPropagation();
            handleRowCheckboxClick(s.zid, idx, e.shiftKey);
        });

        tr.addEventListener('click', (e) => {
            if (e.target.closest('button') || e.target.closest('input') || e.target.closest('a')) return;
            handleRowCheckboxClick(s.zid, idx, e.shiftKey);
        });

        tr.querySelector('.btn-view-tsv').addEventListener('click', () => openTsvInspectorModal(s));
        tr.querySelector('.btn-assign-proj').addEventListener('click', () => openAssignProjectModal(s));
        tr.querySelector('.btn-open-desk').addEventListener('click', () => openSessionInDesk(s.zid));
        tr.querySelector('.btn-open-dict').addEventListener('click', () => openSessionInDict(s.zid));
        tr.querySelector('.btn-delete-sess').addEventListener('click', () => deleteSessionFromLibrary(s.zid));

        tbody.appendChild(tr);
    });

    updateSelectionUI();
}

function getActiveAdminTheme() {
    const body = typeof document !== 'undefined' ? document.body : null;
    if (body && body.classList.contains('theme-light')) return 'light';
    if (body && body.classList.contains('theme-white')) return 'white';
    return 'dark';
}

function openSessionInDesk(zid) {
    const theme = encodeURIComponent(getActiveAdminTheme());
    const url = `/?session_zid=${encodeURIComponent(zid)}&theme=${theme}`;
    window.open(url, '_blank');
}

function openSessionInDict(zid) {
    const theme = encodeURIComponent(getActiveAdminTheme());
    const url = `/?session_zid=${encodeURIComponent(zid)}&view=goldendict&theme=${theme}`;
    window.open(url, '_blank');
}

let _lastMaterializeEpochSec = 0;

function _formatUtcZidFromEpochSec(epochSec) {
    const d = new Date(epochSec * 1000);
    const pad = (n) => String(n).padStart(2, '0');
    return (
        String(d.getUTCFullYear()) +
        pad(d.getUTCMonth() + 1) +
        pad(d.getUTCDate()) +
        pad(d.getUTCHours()) +
        pad(d.getUTCMinutes()) +
        pad(d.getUTCSeconds())
    );
}

function _generateMaterializeZid() {
    const nowSec = Math.floor(Date.now() / 1000);
    const nextSec = nowSec <= _lastMaterializeEpochSec ? _lastMaterializeEpochSec + 1 : nowSec;
    _lastMaterializeEpochSec = nextSec;
    return _formatUtcZidFromEpochSec(nextSec);
}

function _getProjectMaterializeEntry(projectId) {
    const key = String(projectId);
    if (!state.projectMaterialize || typeof state.projectMaterialize !== 'object') {
        state.projectMaterialize = {};
    }
    if (!state.projectMaterialize[key]) {
        state.projectMaterialize[key] = {
            inFlight: false,
            uncertainZid: null,
            uncertainKey: null,
        };
    }
    return state.projectMaterialize[key];
}

function _clearAdminMaterializeUncertain() {
    state.adminMutationEpoch = (Number(state.adminMutationEpoch) || 0) + 1;
    if (!state.projectMaterialize) return;
    Object.keys(state.projectMaterialize).forEach((key) => {
        const item = state.projectMaterialize[key];
        if (item) {
            item.uncertainZid = null;
            item.uncertainKey = null;
        }
    });
}

function _isUncertainMaterializeError(err) {
    if (!err || typeof err.status !== 'number') {
        return true;
    }
    return err.status >= 500;
}

function _navigateMaterializedPopup(popup, persistedZid) {
    const targetUrl = `/?session_zid=${encodeURIComponent(persistedZid)}&theme=${encodeURIComponent(getActiveAdminTheme())}`;
    if (popup) {
        popup.location.href = targetUrl;
    } else {
        window.open(targetUrl, '_blank');
    }
}

async function openProjectInDesk(projectId) {
    const entry = _getProjectMaterializeEntry(projectId);
    if (entry.inFlight) {
        return;
    }
    const startEpoch = Number(state.adminMutationEpoch) || 0;
    const intentKey = JSON.stringify([Number(projectId), 'auto', false]);
    const cmdZid = (entry.uncertainZid && entry.uncertainKey === intentKey)
        ? entry.uncertainZid
        : _generateMaterializeZid();
    let popup = null;
    let persistedZid = '';
    try {
        entry.inFlight = true;
        // Obtain popup synchronously within the original user gesture to prevent popup blocking
        popup = window.open('about:blank', '_blank');
        const res = await apiFetch('/api/v1/admin/projects/synthesize', {
            method: 'POST',
            body: JSON.stringify({
                project_id: projectId,
                materialize: true,
                session_zid: cmdZid,
            }),
        });
        persistedZid = res && res.session_zid ? String(res.session_zid) : '';
        if (!persistedZid) {
            throw new Error('Project materialization did not return a persisted session identity');
        }
        entry.uncertainZid = null;
        entry.uncertainKey = null;
        _navigateMaterializedPopup(popup, persistedZid);
    } catch (e) {
        if (popup && typeof popup.close === 'function') {
            popup.close();
        }
        const currentEpoch = Number(state.adminMutationEpoch) || 0;
        if (!persistedZid && currentEpoch === startEpoch && _isUncertainMaterializeError(e)) {
            entry.uncertainZid = cmdZid;
            entry.uncertainKey = intentKey;
        } else {
            entry.uncertainZid = null;
            entry.uncertainKey = null;
        }
        console.error('[Admin] openProjectInDesk failed:', e);
        if (!e || !e._toastShown) {
            showToast(`Failed to open project in Desk: ${e && e.message ? e.message : 'Unknown error'}`, 'error');
        }
    } finally {
        entry.inFlight = false;
    }
}

function openProjectInDict(projectId) {
    const theme = encodeURIComponent(getActiveAdminTheme());
    const url = `/?project_id=${encodeURIComponent(projectId)}&view=goldendict&theme=${theme}`;
    window.open(url, '_blank');
}

async function deleteSessionFromLibrary(zid) {
    const ok = await showConfirmDialog(`Move session ${zid} to Recycle Bin?`, {
        title: 'Delete Session',
        okLabel: 'Delete'
    });
    if (!ok) return;
    try {
        await apiFetch('/api/v1/admin/sessions/delete', {
            method: 'POST',
            body: JSON.stringify({ session_zid: zid })
        });
        _clearAdminMaterializeUncertain();
        showToast('Session moved to Recycle Bin', 'success');
        state.sessionsExplorer.selectedZids.delete(zid);
        state.sessionsExplorer.excludedZids.delete(zid);
        updateSelectionUI();
        loadSessionsExplorer();
        loadTrash();
        loadProjectTree();
    } catch (e) {
        handleAdminActionError('Failed to delete session', e);
    }
}

// ---------------------------------------------------------------------------
// 5. Recycle Bin (Trash) Management
// ---------------------------------------------------------------------------
function wireDelegatedTrashRestore(listEl) {
    if (!listEl || listEl.dataset.delegatedRestoreWired === '1') return;
    listEl.dataset.delegatedRestoreWired = '1';
    listEl.addEventListener('click', (e) => {
        const btn = e.target && e.target.closest ? e.target.closest('button[data-restore-type]') : null;
        if (!btn) return;
        const type = btn.dataset.restoreType;
        const rawId = btn.dataset.restoreId;
        if (!type || rawId === undefined) return;
        const parsedId = type === 'project' ? parseInt(rawId, 10) : rawId;
        if (typeof window.restoreTrash === 'function') {
            window.restoreTrash(type, parsedId);
        }
    });
}

function createTrashItemElement(titleText, metaText, restoreType, restoreId) {
    const item = document.createElement('div');
    item.className = 'trash-item';
    item.setAttribute('data-testid', 'admin-trash-item');
    item.setAttribute('data-trash-type', String(restoreType));
    item.setAttribute('data-trash-id', String(restoreId));

    const info = document.createElement('div');
    info.className = 'trash-item-info';

    const strong = document.createElement('strong');
    strong.textContent = String(titleText || '');
    info.appendChild(strong);

    const meta = document.createElement('span');
    meta.className = 'text-muted trash-item-meta';
    meta.textContent = String(metaText || '');
    info.appendChild(meta);

    const actions = document.createElement('div');
    actions.className = 'trash-item-actions';

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn btn-secondary btn-sm';
    btn.dataset.restoreType = restoreType;
    btn.dataset.restoreId = String(restoreId);
    btn.setAttribute('data-testid', 'admin-trash-restore');
    btn.textContent = 'Restore';
    actions.appendChild(btn);

    item.appendChild(info);
    item.appendChild(actions);
    return item;
}

async function loadTrash() {
    const sessionsList = document.getElementById('deleted-sessions-list');
    const projectsList = document.getElementById('deleted-projects-list');
    const badge = document.getElementById('trash-count-badge');

    wireDelegatedTrashRestore(sessionsList);
    wireDelegatedTrashRestore(projectsList);

    try {
        const data = await apiFetch('/api/v1/admin/trash');
        state.deletedSessions = data.sessions || [];
        state.deletedProjects = data.projects || [];

        if (badge) {
            const totalCount = state.deletedSessions.length + state.deletedProjects.length;
            badge.textContent = totalCount;
        }

        // Render deleted sessions via safe DOM nodes + delegated events
        if (sessionsList) {
            sessionsList.textContent = '';
            if (state.deletedSessions.length === 0) {
                const empty = document.createElement('div');
                empty.className = 'empty-state';
                empty.textContent = 'No deleted sessions';
                sessionsList.appendChild(empty);
            } else {
                const frag = document.createDocumentFragment();
                for (const s of state.deletedSessions) {
                    frag.appendChild(
                        createTrashItemElement(
                            s.zid,
                            `${s.slug || 'Untitled'} \u2022 Deleted: ${s.deleted_at || ''}`,
                            'session',
                            s.zid
                        )
                    );
                }
                sessionsList.appendChild(frag);
            }
        }

        // Render deleted projects via safe DOM nodes + delegated events
        if (projectsList) {
            projectsList.textContent = '';
            if (state.deletedProjects.length === 0) {
                const empty = document.createElement('div');
                empty.className = 'empty-state';
                empty.textContent = 'No deleted projects';
                projectsList.appendChild(empty);
            } else {
                const frag = document.createDocumentFragment();
                for (const p of state.deletedProjects) {
                    frag.appendChild(
                        createTrashItemElement(
                            p.title,
                            `ID: ${p.id} \u2022 Deleted: ${p.deleted_at || ''}`,
                            'project',
                            p.id
                        )
                    );
                }
                projectsList.appendChild(frag);
            }
        }
    } catch (e) {
        console.error('[Admin] Failed to load trash:', e);
        if (sessionsList) {
            sessionsList.textContent = '';
            const errS = document.createElement('div');
            errS.className = 'empty-state';
            errS.textContent = 'Error loading trash';
            sessionsList.appendChild(errS);
        }

        if (projectsList) {
            projectsList.textContent = '';
            const errP = document.createElement('div');
            errP.className = 'empty-state';
            errP.textContent = 'Error loading trash';
            projectsList.appendChild(errP);
        }
    }
}

window.restoreTrash = async function (type, id) {
    try {
        const payload = type === 'session' ? { zid: id } : { project_id: id };
        await apiFetch('/api/v1/admin/trash/restore', {
            method: 'POST',
            body: JSON.stringify(payload)
        });
        _clearAdminMaterializeUncertain();
        showToast(`Restored ${type}`, 'success');
        loadTrash();
        loadProjectTree();
        loadSessionsExplorer();
    } catch (e) {
        handleAdminActionError(`Failed to restore ${type}`, e);
    }
};

const btnPurgeTrash = document.getElementById('btn-purge-trash');
if (btnPurgeTrash) {
    btnPurgeTrash.addEventListener('click', async () => {
        const ok = await showConfirmDialog('Permanently purge all deleted records from Recycle Bin?', {
            title: 'Purge Recycle Bin',
            okLabel: 'Purge All'
        });
        if (!ok) return;
        try {
            const res = await apiFetch('/api/v1/admin/trash/purge', { method: 'POST', body: JSON.stringify({}) });
            showToast(`Purged ${res.purged_sessions || 0} sessions, ${res.purged_projects || 0} projects`, 'success');
            loadTrash();
        } catch (e) {
            handleAdminActionError('Failed to purge Recycle Bin', e);
        }
    });
}

// ---------------------------------------------------------------------------
// 6. Database Maintenance Suite
// ---------------------------------------------------------------------------
function initMaintenance() {
    const btnSnapshot = document.getElementById('btn-snapshot-backup');
    const btnSqlDump = document.getElementById('btn-sql-dump');
    const btnVacuum = document.getElementById('btn-vacuum-db');
    const snapStatus = document.getElementById('snapshot-status');
    const vacStatus = document.getElementById('vacuum-status');

    btnSnapshot.addEventListener('click', async () => {
        snapStatus.textContent = 'Creating snapshot...';
        try {
            const res = await apiFetch('/api/v1/admin/backup/snapshot', { method: 'POST', body: JSON.stringify({}) });
            snapStatus.textContent = `${res.filename} (${(res.bytes / 1024 / 1024).toFixed(2)} MB)`;
            showToast(`Snapshot created`, 'success');
        } catch (e) {
            snapStatus.textContent = 'Failed';
        }
    });

    btnSqlDump.addEventListener('click', async () => {
        try {
            await downloadAuthenticatedBlob('/api/v1/admin/backup/dump.sql', 'kardenwort-dump.sql');
        } catch (err) {
            showToast(`SQL dump failed: ${err.message}`, 'error');
        }
    });

    btnVacuum.addEventListener('click', async () => {
        vacStatus.textContent = 'Running...';
        btnVacuum.disabled = true;
        try {
            const res = await apiFetch('/api/v1/admin/db/vacuum', { method: 'POST', body: JSON.stringify({}) });
            if (res.completed !== true) throw new Error('Vacuum completion was not acknowledged');
            vacStatus.textContent = 'Finished';
            showToast('Vacuum completed', 'success');
        } catch (e) {
            vacStatus.textContent = 'Failed';
            if (!e || !e._toastShown) {
                showToast(`Vacuum failed: ${e && e.message ? e.message : 'Unknown error'}`, 'error');
            }
        } finally {
            btnVacuum.disabled = false;
        }
    });
}

// ---------------------------------------------------------------------------
// 7. Telemetry & Stats
// ---------------------------------------------------------------------------
async function loadTelemetry() {
    try {
        const data = await apiFetch('/api/v1/admin/telemetry');
        state.telemetry = data;

        const db = data.database || {};
        document.getElementById('metric-db-size').textContent = `${(db.size_bytes / 1024 / 1024 || 0).toFixed(2)} MB`;
        document.getElementById('metric-wal-size').textContent = `WAL: ${(db.wal_size_bytes / 1024 || 0).toFixed(1)} KB`;

        document.getElementById('metric-active-sessions').textContent = db.active_sessions ?? '--';
        document.getElementById('metric-deleted-sessions').textContent = `Deleted: ${db.deleted_sessions ?? '--'}`;

        document.getElementById('metric-total-projects').textContent = db.total_projects ?? '--';
        document.getElementById('metric-root-projects').textContent = `Root projects: ${db.root_projects ?? '--'}`;

        document.getElementById('metric-total-sentences').textContent = db.total_sentences ?? '--';
        document.getElementById('metric-total-words').textContent = `Words: ${db.total_words ?? '--'}`;

        document.getElementById('raw-telemetry-json').textContent = JSON.stringify(data, null, 2);
    } catch (e) {
        document.getElementById('raw-telemetry-json').textContent = 'Error fetching telemetry';
    }
}

if (typeof window !== 'undefined') {
    window.renderSessionsExplorerTable = renderSessionsExplorerTable;
    window.loadSessionsExplorer = loadSessionsExplorer;
    window.updateSelectionUI = updateSelectionUI;
    window.isSessionSelected = isSessionSelected;
    window.clearAllSelections = clearAllSelections;
    window.deleteBatchSelectedSessions = deleteBatchSelectedSessions;
    window.openBatchAssignProjectModal = openBatchAssignProjectModal;
    window.saveAssignProjectModal = saveAssignProjectModal;
}

