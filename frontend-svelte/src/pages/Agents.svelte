<script>
    import { onMount, onDestroy } from 'svelte';
    import { _ } from 'svelte-i18n';
    import Modal from '../components/Modal.svelte';
    import SectionHeader from '../components/SectionHeader.svelte';
    import StatusBadge from '../components/StatusBadge.svelte';
    import ProviderConfig from '../components/ProviderConfig.svelte';
    import FormField from '../components/FormField.svelte';
    import TimezoneSelect from '../components/TimezoneSelect.svelte';
    import { api } from '../lib/api.js';
    import { toast } from '../lib/stores.js';
    import { timeAgo, contextClass } from '../lib/utils.js';
    // Soul templates now served from backend API

    let agentList = [];
    let agentCount = 0;
    let retiredList = [];
    let retiredCount = 0;
    let currentAgent = '';
    let mainAgent = '';
    let refreshInterval;

    // Stats bar (from Fleet)
    let statSessions = '--';
    let statSessionsSub = '';
    let statMessages = '--';
    let statGroups = '--';
    let statScheduler = '--';
    let statSchedulerRunning = false;
    let statSchedulerSub = '';

    // Inline session/token data per agent
    let agentSessionsMap = {};  // name -> [sessions]
    let agentTokensMap = {};    // name -> [tokens]
    let agentTasksMap = {};     // name -> count
    let expandedAgents = new Set();

    // Groups
    let groups = [];
    let groupModalOpen = false;
    let groupName = '';
    let groupMembers = '';

    // Retire modal state
    let retireModalOpen = false;
    let pendingRetireAgent = '';
    let retireConfirmInput = '';

    // Detail panel state
    let openDetailSeq = 0;
    let detailOpen = false;
    let detailName = '';
    let detailModel = '--';
    let detailPermission = '--';
    let detailMaxSessions = '--';
    let detailGroups = '--';
    let detailWorkingDir = '';
    let detailSoul = '';
    let detailUsers = '';
    let detailBoundaries = '';
    let directives = [];
    let tokens = [];
    let files = [];
    let schedules = [];
    let agentSessions = [];
    let streamingSessions = [];
    let channelSessions = {};
    let claudeMdContent = '';
    let claudeMdOriginal = '';
    let editingFile = '';
    let fileEditorOpen = false;
    let fileEditorName = '';
    let fileEditorContent = '';
    let newDirective = '';
    let newDirectivePriority = 0;
    let tokenPlatform = 'telegram';
    let tokenValue = '';
    let tokenRefId = '';
    let globalBotTokens = [];
    let mentionChannels = [];
    let mentionChannelInput = '';
    let mentionError = '';
    let mentionLoading = false;
    let mentionSaving = false;
    let mentionLoaded = false;
    $: platformBotTokens = globalBotTokens.filter(bt => bt.platform === tokenPlatform);

    // Voice config state
    let voiceReply = false;
    let ttsProvider = 'openai';
    let ttsVoice = '';
    let ttsModel = '';
    let transcribeProvider = 'openai';
    let voiceDirty = false;

    // Dream config state
    let dreamEnabled = false;
    let dreamSchedule = '0 3 * * *';
    let dreamTimezone = 'America/Los_Angeles';
    let dreamModel = '';
    let dreamNotify = true;
    let dreamDirty = false;

    // Model provider state
    let providerUrl = '';
    let providerKey = '';
    let providerKeySet = false; // backend reports provider_key_set instead of the plaintext key
    let providerModel = '';
    let providerPreset = 'anthropic'; // 'anthropic' | 'ollama' | 'zai' | 'openrouter' | 'deepseek' | 'codex_cli' | 'custom'
    let providerRef = '';  // ID of a global provider (empty = use agent-specific config)
    let providerDirty = false;
    let thinkingEffort = 'medium';
    let thinkingEffortDirty = false;
    let fallbackModel = 'auto';          // 'auto' | 'off' | model id
    let fallbackModelOther = false;      // typing an id that is not in the list
    let fallbackModelDirty = false;
    let detailIsCodex = false;           // Codex has no fallback model
    let detailIsolationMode = 'local';   // 'local' | 'container' — detail Runtime tab editor state
    let detailContainerImage = '';       // OCI image ref shown/edited in the detail Runtime tab
    let containerRuntime = { enabled: false, binary: null, default_image: null, ready: false, unavailable: true };
    let containerRuntimeLoading = false;
    let containerStatusMap = {};          // agent name -> latest /container-status payload
    let containerStatusTimers = {};       // agent name -> poll interval id
    let containerActionBusy = {};         // agent name -> true while POST is in flight
    let containerAdvancedOpen = false;
    let containerImageOverride = '';
    let globalProviders = [];
    let modelRegistry = [];
    $: anthropicModels = modelRegistry.filter(m => m.provider === 'anthropic');
    $: openaiModels = modelRegistry.filter(m => m.provider === 'openai');

    // Agent skills state
    let agentSkills = [];
    let availableSkills = [];
    let skillCategoryFilter = '';
    let skillsPendingApply = false;
    let createSkillOpen = false;
    let newSkillMd = `---\nname: my-skill\ndescription: What this skill does and when to use it.\n---\n\n# My Skill\n\nInstructions for the agent go here.\n`;
    let showCoreSkills = false;
    let gitSkillUrl = '';
    let gitSkillLoading = false;
    $: visibleSkills = agentSkills.filter(s => showCoreSkills || s.category !== 'core');
    $: coreSkillCount = agentSkills.filter(s => s.category === 'core').length;
    $: claudeMdDirty = claudeMdContent !== claudeMdOriginal;

    // Tab navigation
    let activeTab = 'identity';
    // dirtyTabs: populated when unsaved changes exist on a tab (see #98 for full wiring)
    $: dirtyTabs = new Set([
        ...(claudeMdDirty ? ['identity'] : []),
        ...(voiceDirty ? ['behavior'] : []),
        ...(dreamDirty ? ['behavior'] : []),
        ...(providerDirty ? ['behavior'] : []),
    ]);

    const tabs = [
        { id: 'identity' },
        { id: 'connections' },
        { id: 'model' },
        { id: 'behavior' },
        { id: 'tools' },
        { id: 'scheduling' },
        { id: 'runtime' },
    ];

    // MCP servers state
    let mcpServers = [];
    let mcpModalOpen = false;
    let mcpName = '';
    let mcpType = 'stdio';
    let mcpCommand = '';
    let mcpArgs = '';
    let mcpUrl = '';
    let mcpEnvPairs = [{ key: '', value: '' }];

    // Triggers state
    let triggers = [];
    let triggerModalOpen = false;
    let newTriggerType = 'webhook';
    let newTriggerName = '';
    let newTriggerUrl = '';
    let newTriggerMethod = 'GET';
    let newTriggerCondition = 'status_changed';
    let newTriggerFilePath = '';
    let newTriggerInterval = 300;
    let newTriggerPrompt = '';
    let newTriggerWebhookToken = ''; // shown once after creation
    let creatingTrigger = false;

    // Cron modal state
    let cronModalOpen = false;
    let cronName = '';
    let cronExpression = '';
    let cronPrompt = '';
    let cronOneShot = false;

    // Wizard state
    let wizardOpen = false;
    let wizStep = 0;
    const wizTotalSteps = 5;
    let summoning = false;
    let wizName = '';
    let wizDisplayName = '';
    let wizModel = 'claude-opus-4-6';
    let wizProviderRef = '';       // global provider ID (empty = use Claude tiers or custom)
    let wizCustomProvider = false; // custom provider tile expanded
    let wizProviderPreset = 'anthropic';
    let wizProviderUrl = '';
    let wizProviderKey = '';
    let wizProviderModel = '';     // specific model string for provider/custom
    let wizMode = 'bypassPermissions';
    let wizHeart = 'sidekick';
    let wizRole = 'sidekick';
    let wizAutoStart = true;
    let wizHeartbeatInterval = 300;
    let wizThinkingEffort = 'medium';
    let wizShowAdvanced = false;
    let wizMaxTurns = 0;
    let wizTimeout = 300;
    let wizMaxSessions = 5;
    let wizPlainTextFallback = false;
    let wizTransport = 'tmux';        // 'tmux' | 'sdk' — defaults to tmux for Anthropic, sdk for others
    let wizTransportUserSet = false;  // tracks whether user manually changed the toggle (suppresses auto-default)
    let wizIsolation = 'local';       // 'local' | 'container' — agent isolation mode
    let wizContainerImage = '';       // OCI image ref, required when isolation is 'container'
    let wizIsolationHint = '';        // transient notice when isolation/transport are auto-reconciled
    let wizCustomSoul = '';
    let wizTelegramToken = '';
    let wizDiscordToken = '';
    let wizSlackToken = '';
    let wizTelegramRef = '';
    let wizDiscordRef = '';
    let wizSlackRef = '';

    // Import (OpenClaw migration) state
    let importMode = false;
    let importStep = 1;          // 1=upload, 2=preview, 3=confirm
    /** @type {{ workspace: File|null, config: File|null, lock: File|null }} */
    let importFiles = { workspace: null, config: null, lock: null };
    let importParseId = null;
    let importPreview = null;
    let importLoading = false;
    let importTaskId = null;
    let importProgress = { total: 0, imported: 0, failed: 0, done: false };
    let importDragover = false;
    let importError = null;
    let importAgentName = null;   // final agent name returned by apply
    let importProgressInterval = null;
    let importDirPath = '';
    let importPollAttempts = 0;
    const IMPORT_POLL_MAX = 150; // 5 min at 2s intervals

    // Soul templates served from backend: POST /soul-templates/render

    // Runtime data: presence (status, last_seen) + context %
    let presenceMap = {};  // name -> { status, last_seen }
    let healthMap = {};    // name -> context usage and dedicated login expiry

    async function refreshPresence() {
        try {
            const data = await api('GET', '/agents/presence');
            const m = {};
            for (const a of data.agents || []) m[a.agent] = { status: a.status, last_seen: a.last_seen, streaming: a.streaming };
            presenceMap = m;
        } catch {}
    }

    async function refreshAgentHealth(names) {
        const results = await Promise.allSettled(
            names.map(name => api('GET', `/agents/${name}/health`).then(h => ({
                name, pct: h?.session?.context_used_pct ?? 0, expires: h?.login_expires_at,
            })))
        );
        const next = { ...healthMap };
        for (const r of results) {
            if (r.status === 'fulfilled') next[r.value.name] = r.value;
        }
        healthMap = next;
    }

    function normalizeContainerRuntime(data = {}) {
        return {
            enabled: !!data.enabled,
            binary: data.binary || null,
            default_image: data.default_image || null,
            ready: !!data.ready,
            unavailable: false,
        };
    }

    async function loadContainerRuntime() {
        containerRuntimeLoading = true;
        try {
            const data = await api('GET', '/system/container-runtime');
            containerRuntime = normalizeContainerRuntime(data);
        } catch (e) {
            containerRuntime = { enabled: false, binary: null, default_image: null, ready: false, unavailable: true };
        } finally {
            containerRuntimeLoading = false;
        }
    }

    function containerStatusFor(agentName) {
        return containerStatusMap[agentName] || null;
    }

    function setContainerStatus(agentName, status) {
        containerStatusMap = { ...containerStatusMap, [agentName]: status };
    }

    function containerStatusActive(status) {
        return ['queued', 'validating', 'pulling', 'creating', 'probing', 'applying', 'restarting'].includes(status?.status);
    }

    function containerStatusTone(status) {
        const s = status?.status || '';
        if (s === 'ready') return 'on';
        if (s === 'error') return 'off';
        if (containerStatusActive(status)) return 'busy';
        return 'idle';
    }

    function containerStatusLabel(agent) {
        const status = containerStatusFor(agent.name);
        if (containerStatusActive(status)) return (status.status || 'working').toUpperCase();
        if (status?.status === 'error') return 'ERROR';
        return (agent.isolation_mode || 'local').toLowerCase() === 'container' ? 'CONTAINERIZED' : 'LOCAL';
    }

    function containerStatusStyle(agent) {
        const tone = containerStatusTone(containerStatusFor(agent.name));
        if (tone === 'on') return 'background:var(--tone-success-bg,#d1fae5);color:var(--tone-success-text,#065f46)';
        if (tone === 'off') return 'background:var(--tone-error-bg,#fee2e2);color:var(--tone-error-text,#991b1b)';
        if (tone === 'busy') return 'background:var(--tone-warning-bg,#fef3c7);color:var(--tone-warning-text,#92400e)';
        return 'background:var(--surface-2);color:var(--text-muted)';
    }

    function containerRuntimeMessage() {
        if (containerRuntimeLoading) return 'Checking container runtime...';
        if (containerRuntime.unavailable) return 'Container runtime controls are unavailable on this daemon.';
        if (!containerRuntime.enabled) return 'Container runtime is not enabled on this host.';
        if (containerRuntime.binary !== 'podman') return `Container runtime ${containerRuntime.binary || 'unknown'} is not supported for one-click isolation.`;
        if (!containerRuntime.ready) return 'Container runtime is enabled but not ready.';
        return `Runtime ready${containerRuntime.default_image ? ` · default ${containerRuntime.default_image}` : ''}`;
    }

    function clearContainerStatusTimer(agentName) {
        const timer = containerStatusTimers[agentName];
        if (timer) clearInterval(timer);
        const next = { ...containerStatusTimers };
        delete next[agentName];
        containerStatusTimers = next;
    }

    function stopAllContainerStatusTimers() {
        for (const timer of Object.values(containerStatusTimers)) clearInterval(timer);
        containerStatusTimers = {};
    }

    async function loadContainerStatus(agentName, { quiet = false } = {}) {
        if (!agentName) return null;
        try {
            const status = await api('GET', `/agents/${agentName}/container-status`);
            setContainerStatus(agentName, status);
            if (!containerStatusActive(status)) clearContainerStatusTimer(agentName);
            return status;
        } catch (e) {
            if (!quiet) toast('Failed to load container status: ' + (e?.message || e), 'error');
            clearContainerStatusTimer(agentName);
            return null;
        }
    }

    function pollContainerStatus(agentName) {
        if (!agentName || containerStatusTimers[agentName]) return;
        const timer = setInterval(() => {
            loadContainerStatus(agentName, { quiet: true }).then((status) => {
                if (!status || !containerStatusActive(status)) {
                    refreshAgents();
                    if (agentName === currentAgent) loadStreamingSessions();
                }
            });
        }, 2000);
        containerStatusTimers = { ...containerStatusTimers, [agentName]: timer };
    }

    function containerOperationInFlight(agentName) {
        return !!containerActionBusy[agentName] || containerStatusActive(containerStatusFor(agentName));
    }

    function containerizeDisabled(agent) {
        if (containerOperationInFlight(agent.name)) return true;
        if (!containerRuntime.ready) return true;
        if ((agent.runtime || 'claude_sdk') !== 'claude_sdk') return true;
        return !((containerImageOverride || '').trim() || containerRuntime.default_image);
    }

    function containerizeDisabledReason(agent) {
        if (containerOperationInFlight(agent.name)) return 'Container operation already in progress.';
        if (containerRuntime.unavailable) return 'Backend does not expose one-click container controls yet.';
        if (!containerRuntime.enabled) return 'Set PINKY_CONTAINER_RUNTIME=podman on the daemon host.';
        if (containerRuntime.binary !== 'podman') return 'One-click container isolation currently supports Podman only.';
        if (!containerRuntime.ready) return 'Container runtime is not ready.';
        if ((agent.runtime || 'claude_sdk') !== 'claude_sdk') return 'Container isolation is only available for claude_sdk agents.';
        if (!((containerImageOverride || '').trim() || containerRuntime.default_image)) return 'Set a default image or enter an override image.';
        return '';
    }

    function containerPayload({ force = false } = {}) {
        const payload = { start: true, force };
        const img = (containerImageOverride || '').trim();
        if (img) payload.image = img;
        return payload;
    }

    async function handleContainerActionError(agentName, e, retry) {
        const msg = e?.message || String(e);
        if (msg.startsWith('409:') && msg.toLowerCase().includes('busy') && confirm(`${msg}\n\nForce the transition and stop active sessions?`)) {
            await retry(true);
            return;
        }
        toast(msg, 'error');
        loadContainerStatus(agentName, { quiet: true });
    }

    async function containerizeAgent(agentName, force = false) {
        const agent = agentList.find(a => a.name === agentName) || {};
        if (!force && containerizeDisabled(agent)) {
            toast(containerizeDisabledReason(agent), 'error');
            return;
        }
        containerActionBusy = { ...containerActionBusy, [agentName]: true };
        try {
            const result = await api('POST', `/agents/${agentName}/containerize`, containerPayload({ force }));
            if (result?.status) setContainerStatus(agentName, result);
            pollContainerStatus(agentName);
            toast('Containerizing agent...');
            refreshAgents();
        } catch (e) {
            await handleContainerActionError(agentName, e, (retryForce) => containerizeAgent(agentName, retryForce));
        } finally {
            const next = { ...containerActionBusy };
            delete next[agentName];
            containerActionBusy = next;
        }
    }

    async function decontainerizeAgent(agentName, force = false) {
        if (!force && !confirm(`Return ${agentName} to local execution? The container home volume will be kept.`)) return;
        containerActionBusy = { ...containerActionBusy, [agentName]: true };
        try {
            const result = await api('POST', `/agents/${agentName}/decontainerize`, { start: true, force });
            if (result?.status) setContainerStatus(agentName, result);
            pollContainerStatus(agentName);
            toast('Returning agent to local execution...');
            refreshAgents();
        } catch (e) {
            await handleContainerActionError(agentName, e, (retryForce) => decontainerizeAgent(agentName, retryForce));
        } finally {
            const next = { ...containerActionBusy };
            delete next[agentName];
            containerActionBusy = next;
        }
    }

    function normalizeStreamingSession(agentName, ss) {
        const stats = ss.stats || {};
        const state = ss.connected
            ? (((stats.pending_responses || 0) + (stats.inflight_turns || 0)) > 0 ? 'busy' : 'connected')
            : 'sleeping';
        return {
            id: `${agentName}-${ss.label}`,
            agent_name: agentName,
            label: ss.label,
            model: 'default',
            session_type: ss.label === 'main' ? 'main' : 'streaming',
            state,
            context_used_pct: 0,
            message_count: (stats.messages_sent || 0) + (stats.turns || 0),
            source: 'streaming',
            sdk_session_id: ss.session_id || '',
        };
    }

    async function refreshAgents() {
        try {
            const [data, sessions, groupsData, schedulerStatus, taskStats] = await Promise.all([
                api('GET', '/agents'),
                api('GET', '/sessions'),
                api('GET', '/groups'),
                api('GET', '/scheduler/status'),
                api('GET', '/tasks/stats').catch(() => ({ by_agent: {} })),
            ]);
            agentList = data.agents || [];
            agentCount = data.count;
            mainAgent = data.main_agent || '';

            // Stats bar
            const taskCountByAgent = taskStats.by_agent || {};
            groups = groupsData.groups || [];
            statGroups = groups.length;
            statSchedulerRunning = schedulerStatus.running;
            statScheduler = schedulerStatus.running ? '●' : '○';
            statSchedulerSub = `${schedulerStatus.enabled_schedules} schedule${schedulerStatus.enabled_schedules !== 1 ? 's' : ''}`;

            // Build session map
            const agentNames = new Set(agentList.map(a => a.name));
            const sessMap = {};
            const seenIds = new Set();
            let totalMsgs = 0;
            for (const s of sessions) {
                seenIds.add(s.id);
                totalMsgs += s.message_count || 0;
                const owner = s.agent_name || '';
                if (owner && agentNames.has(owner)) {
                    if (!sessMap[owner]) sessMap[owner] = [];
                    sessMap[owner].push(s);
                } else {
                    for (const aName of agentNames) {
                        if (s.id.startsWith(aName + '-') || s.id === aName) {
                            if (!sessMap[aName]) sessMap[aName] = [];
                            sessMap[aName].push(s);
                            break;
                        }
                    }
                }
            }

            // Fetch streaming sessions per agent
            const streamingResults = await Promise.all(
                agentList.map(a =>
                    api('GET', `/agents/${a.name}/streaming-sessions`).catch(() => ({ sessions: [] }))
                )
            );
            let totalSessions = sessions.length;
            agentList.forEach((agent, i) => {
                const streamingSessions = streamingResults[i].sessions || [];
                for (const ss of streamingSessions) {
                    const normalized = normalizeStreamingSession(agent.name, ss);
                    if (seenIds.has(normalized.id)) continue;
                    seenIds.add(normalized.id);
                    if (!sessMap[agent.name]) sessMap[agent.name] = [];
                    sessMap[agent.name].push(normalized);
                    totalSessions++;
                }
            });

            agentSessionsMap = sessMap;
            agentTasksMap = taskCountByAgent;
            statSessions = totalSessions;
            const running = sessions.filter(s => s.state === 'running').length;
            statSessionsSub = running ? `${running} running` : 'all idle';
            statMessages = totalMsgs;

            // Fetch tokens per agent
            const tokenResults = await Promise.all(
                agentList.map(a => api('GET', `/agents/${a.name}/tokens`).catch(() => ({ tokens: [] })))
            );
            const tokMap = {};
            agentList.forEach((agent, i) => { tokMap[agent.name] = tokenResults[i].tokens || []; });
            agentTokensMap = tokMap;

            // Kick off runtime enrichment in parallel, non-blocking
            refreshPresence();
            refreshAgentHealth(agentList.map(a => a.name));
        } catch (e) {
            console.error('Failed to refresh agents:', e);
            toast('Failed to load agents', 'error');
        }
        try {
            const retired = await api('GET', '/agents/retired');
            retiredList = retired.agents || [];
            retiredCount = retired.count;
        } catch (e) {
            retiredList = [];
            retiredCount = 0;
        }
    }

    function _copyText(text) {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(() => toast('Copied')).catch(() => {
                const ta = document.createElement('textarea');
                ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
                document.body.appendChild(ta); ta.select(); document.execCommand('copy');
                document.body.removeChild(ta); toast('Copied');
            });
        } else {
            const ta = document.createElement('textarea');
            ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
            document.body.appendChild(ta); ta.select(); document.execCommand('copy');
            document.body.removeChild(ta); toast('Copied');
        }
    }

    function toggleAgentExpand(name) {
        if (expandedAgents.has(name)) expandedAgents.delete(name);
        else expandedAgents.add(name);
        expandedAgents = expandedAgents;
    }

    async function restartSession(id) {
        await api('POST', `/sessions/${id}/restart`);
        refreshAgents();
    }

    /**
     * Flip an agent's transport between 'tmux' and 'sdk'.
     * The change is persisted immediately. To take effect, the agent must
     * be STOPPED and re-started (not session-restarted): the transport
     * class is selected when a fresh live session is created, not when an
     * existing session reconnects. See api.py:1975-1981 vs the
     * /agents/{name}/streaming/restart path that only reconnects the
     * existing StreamingSession/TmuxSession instance.
     */
    async function toggleAgentTransport(agentName, currentTransport, runtime) {
        if (runtime && runtime !== 'claude_sdk') {
            toast('Tmux transport requires claude_sdk runtime', 'error');
            return;
        }
        const current = (currentTransport || 'sdk').toLowerCase();
        const next = current === 'tmux' ? 'sdk' : 'tmux';
        try {
            await api('PUT', `/agents/${agentName}`, { transport: next });
            toast(`Transport → ${next.toUpperCase()} (stop and restart agent to apply)`);
            refreshAgents();
        } catch (e) {
            toast('Failed to update transport: ' + (e?.message || e), 'error');
        }
    }

    function openChat(id) {
        // `?session=<id>` is read by Chat's onMount, which selects that exact
        // session after refreshSessions(). The old `/chat#<id>` form was ignored
        // by the router, so the button landed on an empty "select a session".
        window.location.hash = `/chat?session=${encodeURIComponent(id)}`;
    }

    function openGroupModal() { groupName = ''; groupMembers = ''; groupModalOpen = true; }
    async function submitGroup() {
        const members = groupMembers.split(',').map(m => m.trim()).filter(Boolean);
        if (!groupName.trim()) { toast('Group name required', 'error'); return; }
        if (!members.length) { toast('Add at least one member', 'error'); return; }
        try {
            await api('POST', '/groups', { name: groupName, members });
        } catch (e) {
            toast('Failed to create group: ' + (e?.message || e), 'error');
            return;
        }
        groupModalOpen = false;
        toast(`Group "${groupName}" created`);
        refreshAgents();
    }

    function openRetireModal(name) {
        pendingRetireAgent = name;
        retireConfirmInput = '';
        retireModalOpen = true;
    }

    function closeRetireModal() {
        retireModalOpen = false;
        pendingRetireAgent = '';
        retireConfirmInput = '';
    }

    async function confirmRetire() {
        if (!pendingRetireAgent || retireConfirmInput !== pendingRetireAgent) return;
        const name = pendingRetireAgent;
        try {
            await api('DELETE', `/agents/${name}`);
        } catch (e) {
            toast(`Failed to retire ${name}: ` + (e?.message || e), 'error');
            return;
        }
        closeRetireModal();
        toast(`${name} retired`);
        if (currentAgent === name) closeDetail();
        refreshAgents();
    }

    async function restoreAgent(name) {
        await api('POST', `/agents/${name}/restore`);
        toast(`${name} restored`);
        refreshAgents();
    }

    async function setMainAgent(name) {
        await api('PUT', '/settings/main-agent', { agent: name });
        mainAgent = name;
        toast(`${name} is now the main agent`);
    }

    async function openDetail(name) {
        const req = ++openDetailSeq;
        currentAgent = name;
        mentionChannels = [];
        mentionChannelInput = '';
        mentionError = '';
        mentionLoaded = false;
        mentionLoading = false;
        mentionSaving = false;
        activeTab = 'identity';
        try {
            const agent = await api('GET', `/agents/${name}`);
            if (req !== openDetailSeq) return;            // superseded by a newer click
            detailName = agent.display_name || agent.name;
            detailModel = agent.model;
            detailPermission = agent.permission_mode || 'default';
            detailMaxSessions = agent.max_sessions;
            detailGroups = agent.groups.length ? agent.groups.join(', ') : '--';
            detailWorkingDir = agent.working_dir;
            // Prefer CLAUDE.md on disk (agent may have edited it) over DB soul
            try {
                const file = await api('GET', `/agents/${agent.name}/files/CLAUDE.md`);
                if (req !== openDetailSeq) return;
                claudeMdContent = file.content || agent.soul || '';
            } catch {
                if (req !== openDetailSeq) return;
                claudeMdContent = agent.soul || '';
            }
            claudeMdOriginal = claudeMdContent;
            detailSoul = agent.soul || '';
            detailUsers = agent.users || '';
            detailBoundaries = agent.boundaries || '';
            const vc = agent.voice_config || {};
            voiceReply = vc.voice_reply || false;
            ttsProvider = vc.tts_provider || 'openai';
            ttsVoice = vc.tts_voice || '';
            ttsModel = vc.tts_model || '';
            transcribeProvider = vc.transcribe_provider || 'openai';
            voiceDirty = false;
            dreamEnabled = agent.dream_enabled || false;
            dreamSchedule = agent.dream_schedule || '0 3 * * *';
            dreamTimezone = agent.dream_timezone || 'America/Los_Angeles';
            dreamModel = agent.dream_model || '';
            dreamNotify = agent.dream_notify !== false;
            dreamDirty = false;
            providerUrl = agent.provider_url || '';
            providerKey = '';
            providerKeySet = !!(agent.provider_key_set ?? agent.provider_key);
            providerModel = agent.provider_model || '';
            providerRef = agent.provider_ref || '';
            if (providerUrl === 'http://localhost:11434') {
                providerPreset = 'ollama';
            } else if (providerUrl === 'https://api.z.ai/api/anthropic') {
                providerPreset = 'zai';
            } else if (providerUrl === 'https://openrouter.ai/api') {
                providerPreset = 'openrouter';
            } else if (providerUrl === 'https://api.deepseek.com/anthropic') {
                providerPreset = 'deepseek';
            } else if (providerUrl === 'codex_cli') {
                providerPreset = 'codex_cli';
            } else if (providerUrl || providerKeySet) {
                providerPreset = 'custom';
            } else {
                providerPreset = 'anthropic';
            }
            providerDirty = false;
            thinkingEffort = agent.thinking_effort || 'medium';
            thinkingEffortDirty = false;
            fallbackModel = agent.fallback_model || 'auto';
            fallbackModelOther = !['auto', 'off', ...anthropicModels.map(m => m.model_id)].includes(fallbackModel);
            fallbackModelDirty = false;
            detailIsCodex = agent.runtime === 'codex_cli' || agent.provider_url === 'codex_cli';
            detailIsolationMode = (agent.isolation_mode || 'local').toLowerCase();
            detailContainerImage = agent.container_image || '';
            containerImageOverride = '';
            containerAdvancedOpen = false;
            globalProviders = await api('GET', '/providers').catch(() => []);
            globalBotTokens = await api('GET', '/bot-tokens').catch(() => []);
            if (req !== openDetailSeq) return;
            // Clear stale ref if the referenced provider no longer exists
            if (providerRef && !globalProviders.find(p => p.id === providerRef)) providerRef = '';
            detailOpen = true;
            loadDirectives();
            loadTokens();
            loadMentionChannels();
            loadFiles();
            loadSchedules();
            loadSessions();
            loadStreamingSessions();
            loadChannelSessions();
            loadApprovedUsers();
            loadPendingMessages();
            loadAgentSkills();
            loadMcpServers();
            loadTriggers(agent.name);
            loadGroupChats();
            loadContainerStatus(agent.name, { quiet: true }).then((status) => {
                if (status && containerStatusActive(status)) pollContainerStatus(agent.name);
            });
        } catch (e) {
            if (req !== openDetailSeq) return;
            toast(`Failed to open ${name}: ${e.message}`, 'error');
        }
    }

    function closeDetail() {
        openDetailSeq++;
        currentAgent = '';
        detailOpen = false;
        containerAdvancedOpen = false;
        containerImageOverride = '';
    }

    async function saveClaudeMd() {
        await api('PUT', `/agents/${currentAgent}/files/CLAUDE.md`, { content: claudeMdContent });
        claudeMdOriginal = claudeMdContent;
        toast('CLAUDE.md saved');
        loadFiles();
    }
    async function saveVoiceConfig() {
        const vc = { voice_reply: voiceReply, tts_provider: ttsProvider, tts_voice: ttsVoice, tts_model: ttsModel, transcribe_provider: transcribeProvider };
        await api('PUT', `/agents/${currentAgent}`, { voice_config: vc });
        voiceDirty = false;
        toast('Voice config saved');
    }
    async function saveDreamConfig() {
        await api('PUT', `/agents/${currentAgent}`, {
            dream_enabled: dreamEnabled,
            dream_schedule: dreamSchedule,
            dream_timezone: dreamTimezone,
            dream_model: dreamModel,
            dream_notify: dreamNotify,
        });
        dreamDirty = false;
        toast('Dream config saved');
    }
    // Provider preset/selection logic moved to ProviderConfig component
    async function saveProvider() {
        const body = {
            provider_url: providerUrl,
            provider_model: providerModel,
            provider_ref: providerRef,
        };
        // Send the key the user typed; or explicitly clear it when resetting to
        // Anthropic (no custom URL, no global ref). Absent means "keep the saved
        // key", so without the explicit "" the backend's clear path is unreachable.
        if (providerKey) body.provider_key = providerKey;
        else if (!providerUrl && !providerRef) body.provider_key = '';
        await api('PUT', `/agents/${currentAgent}/provider`, body);
        providerKeySet = providerKey ? true : (providerUrl || providerRef ? providerKeySet : false);
        providerKey = '';
        providerDirty = false;
        toast('Provider saved — restart session to apply');
    }
    async function saveThinkingEffort() {
        await api('PUT', `/agents/${currentAgent}/effort`, { effort: thinkingEffort });
        thinkingEffortDirty = false;
        toast('Thinking effort saved — restart session to apply');
    }
    async function saveFallbackModel() {
        try {
            await api('PUT', `/agents/${currentAgent}`, { fallback_model: fallbackModel });
        } catch {
            toast('Fallback model not saved — check the model id', 'error');
            return;
        }
        fallbackModelDirty = false;
        toast('Fallback model saved — restart session to apply');
    }
    async function saveWorkingDir() { if (!detailWorkingDir) { toast('Enter a path', 'error'); return; } await api('PUT', `/agents/${currentAgent}`, { working_dir: detailWorkingDir }); toast('Working directory saved'); refreshAgents(); }

    async function loadDirectives() { const req = openDetailSeq; const data = await api('GET', `/agents/${currentAgent}/directives?active_only=false`); if (req !== openDetailSeq) return; directives = data.directives || []; }
    async function addDirective() { if (!newDirective.trim()) { toast('Enter a directive', 'error'); return; } await api('POST', `/agents/${currentAgent}/directives`, { directive: newDirective.trim(), priority: newDirectivePriority }); newDirective = ''; toast('Directive added'); loadDirectives(); }
    async function removeDirective(id) { if (!confirm('Remove this directive?')) return; await api('DELETE', `/agents/${currentAgent}/directives/${id}`); toast('Directive removed'); loadDirectives(); }
    async function toggleDirective(id, active) { await api('POST', `/agents/${currentAgent}/directives/${id}/toggle?active=${active}`); loadDirectives(); }

    async function loadTokens() { const req = openDetailSeq; const data = await api('GET', `/agents/${currentAgent}/tokens`); if (req !== openDetailSeq) return; tokens = data.tokens || []; }
    async function setToken() {
        const hasGlobalTokens = globalBotTokens.some(bt => bt.platform === tokenPlatform);
        const useRef = hasGlobalTokens && tokenRefId && tokenRefId !== '__manual__';
        if (useRef) {
            await api('PUT', `/agents/${currentAgent}/tokens/${tokenPlatform}`, { token: '', token_ref: tokenRefId });
        } else {
            if (!tokenValue) { toast('Enter a token', 'error'); return; }
            await api('PUT', `/agents/${currentAgent}/tokens/${tokenPlatform}`, { token: tokenValue, token_ref: '' });
        }
        tokenValue = ''; tokenRefId = '';
        toast(`${tokenPlatform} token set`);
        loadTokens();
    }
    async function removeToken(platform) { if (!confirm(`Remove ${platform} token?`)) return; await api('DELETE', `/agents/${currentAgent}/tokens/${platform}`); toast(`${platform} token removed`); loadTokens(); }

    async function loadMentionChannels() {
        const req = openDetailSeq;
        const name = currentAgent;
        mentionLoading = true;
        mentionError = '';
        try {
            const result = await api('GET', `/agents/${encodeURIComponent(name)}/slack/mention-only`);
            if (req !== openDetailSeq) return;
            mentionChannels = result.channels.map(row => row.channel_id);
            mentionLoaded = true;
        } catch (error) {
            if (req === openDetailSeq) mentionError = error.message;
        } finally {
            if (req === openDetailSeq) mentionLoading = false;
        }
    }

    function addMentionChannel() {
        const channel = mentionChannelInput.trim();
        if (channel && !mentionChannels.includes(channel)) mentionChannels = [...mentionChannels, channel];
        mentionChannelInput = '';
    }

    async function saveMentionChannels() {
        const req = openDetailSeq;
        const name = currentAgent;
        mentionSaving = true;
        mentionError = '';
        try {
            const result = await api('PUT', `/agents/${encodeURIComponent(name)}/slack/mention-only`, { channels: mentionChannels });
            if (req !== openDetailSeq) return;
            mentionChannels = result.channels.map(row => row.channel_id);
            toast($_('agents.mention_only_saved'));
        } catch (error) {
            if (req === openDetailSeq) mentionError = error.message;
        } finally {
            if (req === openDetailSeq) mentionSaving = false;
        }
    }

    // MCP Servers
    async function loadMcpServers() { const req = openDetailSeq; try { const data = await api('GET', `/agents/${currentAgent}/mcp-servers`); if (req !== openDetailSeq) return; mcpServers = data.servers || []; } catch { if (req === openDetailSeq) mcpServers = []; } }
    function openMcpModal() { mcpName = ''; mcpType = 'stdio'; mcpCommand = ''; mcpArgs = ''; mcpUrl = ''; mcpEnvPairs = [{ key: '', value: '' }]; mcpModalOpen = true; }
    async function addMcpServer() {
        if (!mcpName.trim()) { toast('Server name required', 'error'); return; }
        const env = {};
        mcpEnvPairs.forEach(p => { if (p.key.trim()) env[p.key.trim()] = p.value; });
        const body = { name: mcpName.trim(), server_type: mcpType, env };
        if (mcpType === 'stdio') {
            body.command = mcpCommand;
            body.args = mcpArgs.trim() ? mcpArgs.split(/\s+/) : [];
        } else {
            body.url = mcpUrl;
        }
        await api('POST', `/agents/${currentAgent}/mcp-servers`, body);
        mcpModalOpen = false;
        toast(`MCP server '${mcpName}' added`);
        loadMcpServers();
    }
    async function removeMcpServer(serverName) { if (!confirm(`Remove MCP server "${serverName}"?`)) return; await api('DELETE', `/agents/${currentAgent}/mcp-servers/${serverName}`); toast(`${serverName} removed`); loadMcpServers(); }
    async function toggleMcpServer(serverName, enabled) { await api('POST', `/agents/${currentAgent}/mcp-servers/${serverName}/toggle?enabled=${enabled}`); loadMcpServers(); }

    // Triggers
    async function loadTriggers(agentName) {
        const req = openDetailSeq;
        try {
            const data = await api('GET', `/agents/${agentName}/triggers`);
            if (req !== openDetailSeq) return;
            triggers = data.triggers || [];
        } catch { if (req === openDetailSeq) triggers = []; }
    }

    async function deleteTrigger(id) {
        if (!confirm('Delete this trigger?')) return;
        await api('DELETE', `/agents/${currentAgent}/triggers/${id}`);
        await loadTriggers(currentAgent);
        toast('Trigger deleted');
    }

    async function toggleTrigger(id, enabled) {
        await api('PUT', `/agents/${currentAgent}/triggers/${id}`, { enabled });
        await loadTriggers(currentAgent);
    }

    async function testTrigger(id) {
        await api('POST', `/agents/${currentAgent}/triggers/${id}/test`);
        toast('Trigger fired');
    }

    async function rotateTriggerToken(id) {
        if (!confirm('Rotate this webhook token? The old token will stop working immediately.')) return;
        try {
            const result = await api('POST', `/agents/${currentAgent}/triggers/${id}/rotate-token`);
            if (result.token) {
                newTriggerWebhookToken = result.token;
                triggerModalOpen = true;
                toast('Token rotated — copy the new token now');
            }
        } catch (e) {
            toast(`Rotate failed: ${e.message}`, 'error');
        }
    }

    function openTriggerModal() {
        newTriggerType = 'webhook';
        newTriggerName = '';
        newTriggerUrl = '';
        newTriggerMethod = 'GET';
        newTriggerCondition = 'status_changed';
        newTriggerFilePath = '';
        newTriggerInterval = 300;
        newTriggerPrompt = '';
        newTriggerWebhookToken = '';
        triggerModalOpen = true;
    }

    async function createTrigger() {
        if (!newTriggerType) { toast('Select a type', 'error'); return; }
        creatingTrigger = true;
        try {
            const payload = {
                trigger_type: newTriggerType,
                name: newTriggerName.trim(),
                prompt_template: newTriggerPrompt.trim(),
                enabled: true,
            };
            if (newTriggerType === 'url') {
                payload.url = newTriggerUrl.trim();
                payload.method = newTriggerMethod;
                payload.condition = newTriggerCondition;
                payload.interval_seconds = Number(newTriggerInterval);
            }
            if (newTriggerType === 'file') {
                payload.file_path = newTriggerFilePath.trim();
                payload.interval_seconds = Number(newTriggerInterval);
            }
            const result = await api('POST', `/agents/${currentAgent}/triggers`, payload);
            newTriggerWebhookToken = result.token || '';
            if (!newTriggerWebhookToken) triggerModalOpen = false;
            await loadTriggers(currentAgent);
            toast('Trigger created');
        } catch (e) {
            toast(`Failed: ${e.message}`, 'error');
        } finally {
            creatingTrigger = false;
        }
    }

    // Agent Skills
    async function loadAgentSkills() {
        const req = openDetailSeq;
        try {
            const data = await api('GET', `/agents/${currentAgent}/skills?enabled_only=false`);
            if (req !== openDetailSeq) return;
            agentSkills = data.skills || [];
        } catch { if (req !== openDetailSeq) return; agentSkills = []; }
        try {
            const params = skillCategoryFilter ? `&category=${skillCategoryFilter}` : '';
            const avail = await api('GET', `/agents/${currentAgent}/skills/available?self_assignable=false${params}`);
            if (req !== openDetailSeq) return;
            availableSkills = avail.skills || [];
        } catch { if (req !== openDetailSeq) return; availableSkills = []; }
        skillsPendingApply = false;
    }
    async function assignSkill(skillName) {
        await api('POST', `/agents/${currentAgent}/skills/${skillName}`, { assigned_by: 'user' });
        toast(`Skill '${skillName}' assigned`);
        skillsPendingApply = true;
        loadAgentSkills();
    }
    async function removeAgentSkill(skillName) {
        if (!confirm(`Remove skill "${skillName}" from ${currentAgent}?`)) return;
        await api('DELETE', `/agents/${currentAgent}/skills/${skillName}`);
        toast(`Skill '${skillName}' removed`);
        skillsPendingApply = true;
        loadAgentSkills();
    }
    async function toggleAgentSkill(skillName, enable) {
        await api('POST', `/agents/${currentAgent}/skills/${skillName}/${enable ? 'enable' : 'disable'}`);
        skillsPendingApply = true;
        loadAgentSkills();
    }
    async function applySkills() {
        toast('Applying skills — session may restart...', 'info');
        const result = await api('POST', `/agents/${currentAgent}/skills/apply`);
        skillsPendingApply = false;
        if (result.session_restarted) {
            toast('Skills applied — session restarted');
        } else {
            toast('Skills applied');
        }
        loadAgentSkills();
    }
    async function installSkillFromGit() {
        if (!gitSkillUrl.trim()) { toast('Enter a git URL', 'error'); return; }
        gitSkillLoading = true;
        try {
            const result = await api('POST', '/skills/from-git', { url: gitSkillUrl, agent_name: currentAgent });
            const names = [...(result.registered || []), ...(result.updated || [])];
            toast(`Installed ${names.length} skill${names.length !== 1 ? 's' : ''}: ${names.join(', ')}`);
            gitSkillUrl = '';
            skillsPendingApply = names.length > 0;
            loadAgentSkills();
        } catch (e) { toast(e.message || 'Failed to install from git', 'error'); }
        gitSkillLoading = false;
    }
    async function createSkillFromMd() {
        if (!newSkillMd.trim()) { toast('Enter SKILL.md content', 'error'); return; }
        try {
            const result = await api('POST', '/skills/from-md', { content: newSkillMd, agent_name: currentAgent });
            toast(`Skill '${result.name}' created and assigned`);
            createSkillOpen = false;
            newSkillMd = `---\nname: my-skill\ndescription: What this skill does and when to use it.\n---\n\n# My Skill\n\nInstructions for the agent go here.\n`;
            skillsPendingApply = true;
            loadAgentSkills();
        } catch (e) { toast(e.message || 'Failed to create skill', 'error'); }
    }

    async function loadFiles() { const req = openDetailSeq; const data = await api('GET', `/agents/${currentAgent}/files`); if (req !== openDetailSeq) return; files = data.exists ? (data.files || []) : []; }
    async function editFile(filename) { const data = await api('GET', `/agents/${currentAgent}/files/${filename}`); editingFile = filename; fileEditorName = filename; fileEditorContent = data.content; fileEditorOpen = true; }
    function closeFileEditor() { fileEditorOpen = false; editingFile = ''; }
    async function saveFile() { await api('PUT', `/agents/${currentAgent}/files/${editingFile}`, { content: fileEditorContent }); toast(`${editingFile} saved`); loadFiles(); }

    async function loadSchedules() { const req = openDetailSeq; const data = await api('GET', `/agents/${currentAgent}/schedules?enabled_only=false`); if (req !== openDetailSeq) return; schedules = data.schedules || []; }
    function closeCronModal() { cronModalOpen = false; cronName = ''; cronExpression = ''; cronPrompt = ''; cronOneShot = false; }
    function describeCron(expr) {
        const [min, hour, dom, mon, dow] = expr.trim().split(/\s+/);
        const parts = [];
        if (min === '0' && hour !== '*') parts.push(`at ${hour}:00`);
        else if (min !== '*' && hour !== '*') parts.push(`at ${hour}:${min.padStart(2,'0')}`);
        else if (min !== '*') parts.push(`at minute ${min}`);
        if (hour === '*' && min === '*') parts.push('every minute');
        else if (hour === '*') parts.push('every hour');
        if (dom !== '*') parts.push(`on day ${dom}`);
        if (mon !== '*') parts.push(`in month ${mon}`);
        if (dow === '1-5') parts.push('weekdays');
        else if (dow === '0,6') parts.push('weekends');
        else if (dow !== '*') parts.push(`on weekday ${dow}`);
        return parts.join(', ') || expr;
    }
    async function submitCronJob() {
        if (!cronName || !cronExpression) return;
        // Validate cron expression (5 fields: min hour day month weekday)
        const cronParts = cronExpression.trim().split(/\s+/);
        if (cronParts.length !== 5) {
            toast('Cron needs exactly 5 fields: min hour day month weekday', 'error');
            return;
        }
        // Range-aware validation: check each field against its valid range
        const cronRanges = [[0,59],[0,23],[1,31],[1,12],[0,7]];
        const cronLabels = ['minute','hour','day','month','weekday'];
        function validateCronField(field, min, max) {
            if (field === '*') return true;
            // Handle */N step
            if (field.startsWith('*/')) {
                const step = parseInt(field.slice(2));
                return !isNaN(step) && step >= 1 && step <= max;
            }
            // Split by comma for lists
            for (const part of field.split(',')) {
                // Handle range (N-M) and range with step (N-M/S)
                const [range, step] = part.split('/');
                if (step !== undefined) {
                    const s = parseInt(step);
                    if (isNaN(s) || s < 1) return false;
                }
                if (range.includes('-')) {
                    const [lo, hi] = range.split('-').map(Number);
                    if (isNaN(lo) || isNaN(hi) || lo < min || hi > max || lo > hi) return false;
                } else {
                    const n = parseInt(range);
                    if (isNaN(n) || n < min || n > max) return false;
                }
            }
            return true;
        }
        for (let i = 0; i < 5; i++) {
            if (!validateCronField(cronParts[i], cronRanges[i][0], cronRanges[i][1])) {
                toast(`Invalid ${cronLabels[i]} field: "${cronParts[i]}" (range: ${cronRanges[i][0]}-${cronRanges[i][1]})`, 'error');
                return;
            }
        }
        await api('POST', `/agents/${currentAgent}/schedules`, { name: cronName, cron: cronExpression, prompt: cronPrompt || `Scheduled wake: ${cronName}`, one_shot: cronOneShot });
        toast(`Cron job "${cronName}" added`);
        closeCronModal();
        loadSchedules();
    }
    async function toggleSchedule(id, enabled) { await api('POST', `/agents/${currentAgent}/schedules/${id}/toggle?enabled=${enabled}`); loadSchedules(); }
    async function removeSchedule(id) { if (!confirm('Remove this schedule?')) return; await api('DELETE', `/agents/${currentAgent}/schedules/${id}`); toast('Schedule removed'); loadSchedules(); }

    async function loadSessions() { const req = openDetailSeq; const data = await api('GET', `/agents/${currentAgent}/sessions`); if (req !== openDetailSeq) return; agentSessions = data.sessions || []; }

    async function loadStreamingSessions() {
        const req = openDetailSeq;
        const data = await api('GET', `/agents/${currentAgent}/streaming-sessions`);
        if (req !== openDetailSeq) return;
        streamingSessions = data.sessions || [];
    }
    async function loadChannelSessions() {
        const req = openDetailSeq;
        const data = await api('GET', `/agents/${currentAgent}/channel-sessions`);
        if (req !== openDetailSeq) return;
        channelSessions = {};
        for (const m of (data.mappings || [])) {
            channelSessions[m.chat_id] = m.session_label;
        }
    }
    async function setChannelSession(chatId, label) {
        await api('PUT', `/agents/${currentAgent}/channel-sessions/${encodeURIComponent(chatId)}?session_label=${encodeURIComponent(label)}`);
        toast(`Channel assigned to ${label}`);
        loadChannelSessions();
    }
    async function createStreamingSession() {
        const label = prompt('Session label (e.g. "group-chat"):');
        if (!label || !label.trim()) return;
        try {
            await api('POST', `/agents/${currentAgent}/streaming-sessions?label=${encodeURIComponent(label.trim())}`);
            toast(`Streaming session "${label.trim()}" created`);
            loadStreamingSessions();
        } catch (e) { toast(e.message || 'Failed to create session', 'error'); }
    }
    async function deleteStreamingSession(label) {
        if (!confirm(`Delete streaming session "${label}"?`)) return;
        await api('DELETE', `/agents/${currentAgent}/streaming-sessions/${encodeURIComponent(label)}`);
        toast(`Streaming session "${label}" deleted`);
        loadStreamingSessions();
    }

    // Approved users
    let approvedUsers = [];
    let newUserChatId = '';
    let newUserName = '';
    async function loadApprovedUsers() { const req = openDetailSeq; const data = await api('GET', `/agents/${currentAgent}/approved-users`); if (req !== openDetailSeq) return; approvedUsers = data.users || []; }
    async function approveUser() {
        if (!newUserChatId.trim()) { toast('Enter a chat ID', 'error'); return; }
        await api('POST', `/agents/${currentAgent}/approved-users`, { chat_id: newUserChatId.trim(), display_name: newUserName.trim() });
        toast(`User ${newUserName || newUserChatId} approved`);
        newUserChatId = ''; newUserName = '';
        loadApprovedUsers();
    }
    async function denyUser(chatId) { await api('PUT', `/agents/${currentAgent}/approved-users/${chatId}/deny`); toast('User denied'); loadApprovedUsers(); loadPendingMessages(); }
    async function revokeUser(chatId) { if (!confirm('Revoke this user\'s access?')) return; await api('DELETE', `/agents/${currentAgent}/approved-users/${chatId}`); toast('User revoked'); loadApprovedUsers(); }

    // Pending messages (broker)
    let pendingMessages = {};
    let pendingUserCount = 0;
    let pendingTotalCount = 0;
    async function loadPendingMessages() {
        const req = openDetailSeq;
        const data = await api('GET', `/agents/${currentAgent}/pending-messages`);
        if (req !== openDetailSeq) return;
        pendingMessages = data.by_sender || {};
        pendingUserCount = data.pending_users || 0;
        pendingTotalCount = data.total_messages || 0;
    }
    async function approveAndDeliver(chatId, displayName) {
        await api('POST', `/agents/${currentAgent}/approved-users`, { chat_id: chatId, display_name: displayName || '' });
        toast(`User ${displayName || chatId} approved — delivering messages`);
        loadApprovedUsers();
        loadPendingMessages();
    }
    async function denyPendingUser(chatId) {
        await api('PUT', `/agents/${currentAgent}/approved-users/${chatId}/deny`);
        await api('DELETE', `/agents/${currentAgent}/pending-messages/${chatId}`);
        toast('User denied, messages discarded');
        loadApprovedUsers();
        loadPendingMessages();
    }

    // Group chats (broker)
    let groupChats = [];
    async function loadGroupChats() {
        const req = openDetailSeq;
        const data = await api('GET', `/agents/${currentAgent}/group-chats`);
        if (req !== openDetailSeq) return;
        groupChats = data.group_chats || [];
    }
    async function setGroupAlias(chatId, alias) {
        await api('PUT', `/agents/${currentAgent}/group-chats/${chatId}?alias=${encodeURIComponent(alias)}`);
        toast('Alias updated');
        loadGroupChats();
    }
    async function deactivateGroup(chatId) {
        if (!confirm('Deactivate this group chat?')) return;
        await api('DELETE', `/agents/${currentAgent}/group-chats/${chatId}`);
        toast('Group deactivated');
        loadGroupChats();
    }

    // Wizard
    let wizPronouns = '';
    function openWizard() { wizStep = -1; importMode = false; importStep = 1; importFiles = { workspace: null, config: null, lock: null }; importDirPath = ''; importParseId = null; importPreview = null; importLoading = false; importTaskId = null; importProgress = { total: 0, imported: 0, failed: 0, done: false }; importDragover = false; importError = null; importAgentName = null; if (importProgressInterval) { clearInterval(importProgressInterval); importProgressInterval = null; } wizName = ''; wizDisplayName = ''; wizPronouns = ''; wizModel = 'claude-opus-4-6'; wizProviderRef = ''; wizCustomProvider = false; wizProviderPreset = 'anthropic'; wizProviderUrl = ''; wizProviderKey = ''; wizProviderModel = ''; wizMode = 'bypassPermissions'; wizHeart = 'sidekick'; wizRole = 'sidekick'; wizAutoStart = true; wizHeartbeatInterval = 300; wizThinkingEffort = 'medium'; wizShowAdvanced = false; wizMaxTurns = 0; wizTimeout = 300; wizMaxSessions = 5; wizPlainTextFallback = false; wizTransport = 'tmux'; wizTransportUserSet = false; wizIsolation = 'local'; wizContainerImage = ''; wizIsolationHint = ''; wizCustomSoul = ''; wizTelegramToken = ''; wizDiscordToken = ''; wizSlackToken = ''; wizTelegramRef = ''; wizDiscordRef = ''; wizSlackRef = ''; globalProviders = []; api('GET', '/providers').then(d => { globalProviders = d || []; }).catch(() => { globalProviders = []; }); api('GET', '/bot-tokens').then(d => { globalBotTokens = d || []; }).catch(() => { globalBotTokens = []; }); wizardOpen = true; }
    function closeWizard() { if (importProgressInterval) { clearInterval(importProgressInterval); importProgressInterval = null; } wizardOpen = false; }

    // Import (OpenClaw migration) helpers
    async function importParse() {
        if (!importDirPath && !importFiles.workspace) { toast('Enter a directory path or select a zip file', 'error'); return; }
        importLoading = true;
        importError = null;
        try {
            let resp;
            if (importDirPath) {
                // Directory path — send as JSON to the dir-parse endpoint
                resp = await fetch('/api/migrate/openclaw/parse_dir', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    credentials: 'same-origin',
                    body: JSON.stringify({ dir_path: importDirPath }),
                });
            } else {
                const fd = new FormData();
                fd.append('workspace_zip', importFiles.workspace);
                if (importFiles.config) fd.append('openclaw_json', importFiles.config);
                if (importFiles.lock) fd.append('clawhub_lock', importFiles.lock);
                resp = await fetch('/api/migrate/openclaw/parse', { method: 'POST', body: fd, credentials: 'same-origin' });
            }
            if (!resp.ok) { const t = await resp.text(); throw new Error(t); }
            const parsed = await resp.json();
            importParseId = parsed.parse_id || parsed.id || null;
            // Go to preview
            importLoading = true;
            importStep = 2;
            const previewResp = await fetch('/api/migrate/openclaw/preview', { method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin', body: JSON.stringify(parsed) });
            if (!previewResp.ok) { const t = await previewResp.text(); throw new Error(t); }
            importPreview = await previewResp.json();
        } catch (e) {
            importError = e.message || String(e);
            importStep = 1;
        } finally {
            importLoading = false;
        }
    }

    async function importApply() {
        if (!importPreview) return;
        importLoading = true;
        importError = null;
        try {
            const resp = await fetch('/api/migrate/openclaw/apply', { method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin', body: JSON.stringify(importPreview) });
            if (!resp.ok) { const t = await resp.text(); throw new Error(t); }
            const result = await resp.json();
            importAgentName = result.agent_name;
            importTaskId = result.task_id;
            importProgress = { total: 0, imported: 0, failed: 0, done: false };
            importStep = 3;
            importLoading = false;
            // Start polling with timeout guard
            importPollAttempts = 0;
            importProgressInterval = setInterval(async () => {
                importPollAttempts++;
                if (importPollAttempts > IMPORT_POLL_MAX) {
                    clearInterval(importProgressInterval); importProgressInterval = null;
                    importError = 'Memory import timed out — check agent state in the dashboard.';
                    return;
                }
                try {
                    const sr = await fetch(`/api/migrate/openclaw/status/${importTaskId}`, { credentials: 'same-origin' });
                    if (sr.ok) {
                        const s = await sr.json();
                        importProgress = s;
                        if (s.done) { clearInterval(importProgressInterval); importProgressInterval = null; refreshAgents(); }
                    } else if (sr.status === 404) {
                        // Task expired or server restarted
                        clearInterval(importProgressInterval); importProgressInterval = null;
                        importError = 'Import task not found — the server may have restarted. Check agent state in the dashboard.';
                    }
                } catch {}
            }, 2000);
        } catch (e) {
            importError = e.message || String(e);
            importLoading = false;
        }
    }

    function importStatusBadgeStyle(status) {
        if (status === 'ok') return 'background:var(--tone-success-bg,#d1fae5);color:var(--tone-success-text,#065f46)';
        if (status === 'warn') return 'background:var(--tone-warning-bg,#fef3c7);color:var(--tone-warning-text,#92400e)';
        return 'background:rgba(239,68,68,0.15);color:var(--red,#ef4444)';
    }
    function importStatusIcon(status) {
        if (status === 'ok') return 'check_circle';
        if (status === 'warn') return 'warning';
        return 'error';
    }

    function wizardPrev() { if (wizStep > -1) wizStep--; }
    async function wizardNext() {
        if (wizStep === 0) {
            if (!wizName.trim()) { toast('Give your agent a name', 'error'); return; }
            if (!/^[a-z0-9_-]+$/.test(wizName)) { toast('Lowercase letters, numbers, hyphens only', 'error'); return; }
        }
        if (wizStep < wizTotalSteps - 1) { wizStep++; return; }
        // Summon!
        if (wizIsolation === 'container' && !wizContainerImage.trim()) { toast('Container image is required for container isolation', 'error'); return; }
        if (summoning) return;
        summoning = true;
        try {
            const platforms = [wizTelegramToken && 'telegram', wizDiscordToken && 'discord', wizSlackToken && 'slack'].filter(Boolean);
            const soulResp = await api('POST', '/soul-templates/render', {
                type: wizHeart,
                name: wizDisplayName || wizName,
                model: wizModel,
                mode: wizMode,
                pronouns: wizPronouns,
                platforms,
                heartbeat_interval: wizHeartbeatInterval,
                custom_soul: wizCustomSoul,
            });
            let soul = soulResp.soul;
            // Determine the model alias to register — use 'opus' default if using a provider
            const registerModel = (!wizProviderRef && !wizCustomProvider && wizProviderUrl !== 'codex_cli') ? wizModel : (wizProviderModel || 'claude-sonnet-4-6');
            // Runtime selection: codex_cli runtime when Codex is picked, else claude_sdk.
            // Custom Anthropic-compatible providers still use claude_sdk (provider_url overrides at SDK level).
            const registerRuntime = wizProviderUrl === 'codex_cli' ? 'codex_cli' : 'claude_sdk';
            await api('POST', '/agents', { name: wizName, display_name: wizDisplayName, model: registerModel, permission_mode: wizMode, soul, role: wizRole, auto_start: wizAutoStart, heartbeat_interval: wizHeartbeatInterval, thinking_effort: wizThinkingEffort, max_turns: wizMaxTurns, timeout: wizTimeout, max_sessions: wizMaxSessions, plain_text_fallback: wizPlainTextFallback, runtime: registerRuntime, transport: wizIsAnthropic ? wizTransport : 'sdk', isolation_mode: wizIsolation, container_image: wizIsolation === 'container' ? wizContainerImage.trim() : '' });
            // Apply provider config if a global provider, custom endpoint, or Codex was selected
            if (wizProviderRef || wizCustomProvider || wizProviderUrl === 'codex_cli') {
                await api('PUT', `/agents/${wizName}/provider`, {
                    provider_url: wizProviderUrl,
                    provider_key: wizProviderKey,
                    provider_model: wizProviderModel,
                    provider_ref: wizProviderRef,
                });
            }
            if (wizTelegramToken || (wizTelegramRef && wizTelegramRef !== '__manual__'))
                await api('PUT', `/agents/${wizName}/tokens/telegram`, { token: wizTelegramToken, token_ref: (wizTelegramRef && wizTelegramRef !== '__manual__') ? wizTelegramRef : '' });
            if (wizDiscordToken || (wizDiscordRef && wizDiscordRef !== '__manual__'))
                await api('PUT', `/agents/${wizName}/tokens/discord`, { token: wizDiscordToken, token_ref: (wizDiscordRef && wizDiscordRef !== '__manual__') ? wizDiscordRef : '' });
            if (wizSlackToken || (wizSlackRef && wizSlackRef !== '__manual__'))
                await api('PUT', `/agents/${wizName}/tokens/slack`, { token: wizSlackToken, token_ref: (wizSlackRef && wizSlackRef !== '__manual__') ? wizSlackRef : '' });
            const label = wizAutoStart ? 'main' : 'chat';
            await api('POST', `/agents/${wizName}/streaming-sessions?label=${encodeURIComponent(label)}`);
            closeWizard();
            toast(`${wizDisplayName || wizName} has been summoned`);
            refreshAgents();
        } catch (err) {
            toast(err.message, 'error');
        } finally {
            summoning = false;
        }
    }

    $: wizSummaryPlatforms = [
        (wizTelegramToken || (wizTelegramRef && wizTelegramRef !== '__manual__')) && 'Telegram',
        (wizDiscordToken || (wizDiscordRef && wizDiscordRef !== '__manual__')) && 'Discord',
        (wizSlackToken || (wizSlackRef && wizSlackRef !== '__manual__')) && 'Slack',
    ].filter(Boolean);

    // Anthropic-runtime detection: true when the wizard is configured for the built-in Claude SDK path.
    // Tmux transport only works on runtime=claude_sdk, so this gates the toggle.
    $: wizIsAnthropic = !wizProviderRef && !wizCustomProvider && wizProviderUrl !== 'codex_cli';

    // Auto-default transport based on provider, unless user has manually flipped the toggle.
    // Anthropic → tmux (the new default). Codex/custom → sdk (tmux is incompatible).
    $: if (!wizTransportUserSet) {
        wizTransport = wizIsAnthropic ? 'tmux' : 'sdk';
    } else if (!wizIsAnthropic && wizTransport === 'tmux') {
        // Hard override: tmux is incompatible with non-Anthropic runtimes; force sdk.
        // Also clear the user-set flag so flipping back to Anthropic re-applies the
        // tmux default — otherwise the override would be sticky across provider flips.
        wizTransport = 'sdk';
        wizTransportUserSet = false;
    }

    // Container isolation only runs through the tmux transport (the daemon rejects
    // container + non-tmux spawns with a 400). If the effective transport stops being
    // tmux while container is selected (SDK clicked, or provider flipped non-Anthropic),
    // snap isolation back to local so the POST payload can never be container+non-tmux.
    $: if (wizIsolation === 'container' && (wizIsAnthropic ? wizTransport : 'sdk') !== 'tmux') {
        wizIsolation = 'local';
        wizIsolationHint = 'Container isolation requires the tmux transport - switched back to local.';
    }

    async function loadModels() {
        try { modelRegistry = await api('GET', '/models'); } catch(e) { console.warn('Failed to load models:', e); }
    }
    onMount(() => {
        refreshAgents();
        loadModels();
        loadContainerRuntime();
        refreshInterval = setInterval(refreshAgents, 15000);
    });
    onDestroy(() => {
        clearInterval(refreshInterval);
        stopAllContainerStatusTimers();
        if (importProgressInterval) { clearInterval(importProgressInterval); importProgressInterval = null; }
    });
</script>

<div class="content">
    <!-- Stats Bar -->
    <div class="stats-grid">
        <div class="stat-card"><div class="stat-label">Agents</div><div class="stat-value">{agentCount}</div><div class="stat-sub">{agentList.filter(a => a.enabled).length} active</div></div>
        <div class="stat-card"><div class="stat-label">Sessions</div><div class="stat-value">{statSessions}</div><div class="stat-sub">{statSessionsSub}</div></div>
        <div class="stat-card"><div class="stat-label">Messages</div><div class="stat-value">{statMessages}</div></div>
        <div class="stat-card"><div class="stat-label">Groups</div><div class="stat-value">{statGroups}</div></div>
        <div class="stat-card"><div class="stat-label">Scheduler</div><div class="stat-value" style="color:{statSchedulerRunning ? 'var(--green)' : 'var(--red)'}">{statScheduler}</div><div class="stat-sub">{statSchedulerSub}</div></div>
    </div>

    <!-- Agent Cards -->
    <div class="section">
        <div class="section-header">
            <div class="section-title">{$_('agents.title')} <span style="font-weight:400;color:var(--gray-mid)">({agentCount})</span></div>
            <button class="btn btn-primary" on:click={openWizard}>+ {$_('agents.new_agent')}</button>
        </div>
        <div class="section-body">
            {#if agentList.length === 0}
                <div class="empty">{$_('agents.no_agents')}</div>
            {:else}
                <div class="agent-grid">
                    {#each agentList as a}
                        {@const agentPresence = presenceMap[a.name] || {}}
                        {@const agentStatus = a.working_status === 'working' ? 'working' : (agentPresence.status || 'unknown')}
                        {@const statusColor = agentStatus === 'working' ? 'var(--green)' : agentStatus === 'online' || agentStatus === 'idle' ? 'var(--yellow)' : 'var(--text-muted)'}
                        {@const statusText = agentStatus === 'working' ? 'working' : agentStatus === 'online' ? 'idle' : agentStatus}
                        {@const agentCtxPct = healthMap[a.name]?.pct ?? 0}
                        {@const loginEnd = healthMap[a.name]?.expires}
                        {@const remaining = Date.parse(loginEnd) - Date.now()}
                        {@const nudgePct = a.restart_threshold_pct || 80}
                        {@const ctxRatio = agentCtxPct / nudgePct}
                        {@const ctxColor = ctxRatio >= 1 ? 'var(--red)' : ctxRatio >= 0.75 ? 'var(--yellow)' : 'var(--green)'}
                        {@const aSessions = agentSessionsMap[a.name] || []}
                        {@const aTokens = agentTokensMap[a.name] || []}
                        {@const aTasks = agentTasksMap[a.name] || 0}
                        {@const isExpanded = expandedAgents.has(a.name)}
                        <div class="agent-card" role="button" tabindex="0" aria-expanded={isExpanded} on:click={() => toggleAgentExpand(a.name)} on:keydown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggleAgentExpand(a.name); } }}>
                            <!-- Header: dot + name + status -->
                            <div class="agent-header">
                                <div class="agent-dot" style="background:{statusColor}"></div>
                                <div class="agent-name">{a.display_name || a.name}</div>
                                <span class="agent-status-tag" style="color:{statusColor}">{statusText}</span>
                            </div>

                            <!-- Work summary -->
                            <div class="agent-work">
                                {#if aTasks > 0}
                                    <span style="color:var(--text-secondary)">{aTasks} task{aTasks > 1 ? 's' : ''}</span>
                                {:else if agentStatus === 'working'}
                                    <span style="color:var(--green);font-weight:600">Processing...</span>
                                {:else if agentPresence.streaming}
                                    <span style="color:var(--text-muted);font-style:italic">Listening</span>
                                {:else}
                                    <span style="color:var(--text-muted);font-style:italic">No active session</span>
                                {/if}
                            </div>

                            {#if loginEnd && Number.isFinite(remaining)}
                                <div class="login-expiry" class:expired={remaining <= 0} class:soon={remaining > 0 && remaining <= 7 * 86400000}>
                                    {remaining <= 0 ? $_('agents.login_expired') : $_('agents.login_expires')}
                                    <time datetime={loginEnd}>{new Date(loginEnd).toLocaleString(undefined, {
                                        year: 'numeric', month: 'short', day: 'numeric',
                                        hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
                                    })}</time>
                                </div>
                            {/if}

                            <!-- Context bar + stats -->
                            <div class="agent-stats">
                                <div class="agent-stat">
                                    <div class="stat-bar-wrap" title="Context {agentCtxPct.toFixed(0)}% · nudge at {nudgePct}%">
                                        <div class="stat-bar" style="width:{Math.min(agentCtxPct / nudgePct * 100, 100)}%;background:{ctxColor}"></div>
                                    </div>
                                    <span class="stat-val" style="color:{ctxColor}">{agentCtxPct.toFixed(0)}%</span>
                                </div>
                                <div class="agent-meta-stats">
                                    <span>{aSessions.length} sess</span>
                                    {#each aTokens.filter(t => t.token_set && t.enabled) as t}
                                        <span class="meta-dot">·</span>
                                        <span class="platform-tag">{t.platform}</span>
                                    {/each}
                                </div>
                            </div>

                            <!-- Tags row -->
                            <div class="agent-tags">
                                {#if a.name === mainAgent}<span class="badge" style="background:var(--tone-warning-bg);color:var(--tone-warning-text)">main</span>{/if}
                                <span class="agent-model-tag">{a.model}</span>
                                <span class="badge" style={containerStatusStyle(a)}>{containerStatusLabel(a)}</span>
                                {#if !a.enabled}<span class="badge badge-off">disabled</span>{/if}
                                {#each a.groups as g}<span class="badge badge-group">{g}</span>{/each}
                                {#each aSessions.filter(s => s.sdk_session_id) as s}
                                    <span class="badge" role="button" tabindex="0" aria-label="Copy session ID" style="background:var(--surface-2);color:var(--text-muted);font-family:monospace;font-size:0.6rem;cursor:pointer" title="CC Session: {s.sdk_session_id}" on:click|stopPropagation={() => _copyText(s.sdk_session_id)} on:keydown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); e.stopPropagation(); _copyText(s.sdk_session_id); } }}>{s.sdk_session_id}</span>
                                {/each}
                            </div>

                            <!-- Expanded detail -->
                            {#if isExpanded}
                                <div class="agent-inline-detail">
                                    {#each aTokens as t}
                                        <div class="outreach-row">
                                            <span class="badge badge-platform">{t.platform}</span>
                                            <span class="badge badge-{t.token_set ? 'on' : 'off'}">{t.token_set ? 'Connected' : 'No token'}</span>
                                            <span class="badge badge-{t.enabled ? 'on' : 'off'}">{t.enabled ? 'Active' : 'Disabled'}</span>
                                        </div>
                                    {/each}
                                    {#each aSessions as s}
                                        <div class="session-row">
                                            <span class="session-id">{s.id.replace(a.name + '-', '')}</span>
                                            <span class="badge badge-{s.state}">{s.state}</span>
                                            <div style="display:flex;align-items:center;gap:0.3rem">
                                                <div class="context-bar" style="width:50px">
                                                    <div class="context-fill {contextClass(s.context_used_pct)}" style="width:{Math.min(s.context_used_pct, 100)}%"></div>
                                                </div>
                                                <span style="font-size:0.65rem;color:var(--gray-mid)">{s.context_used_pct}%</span>
                                            </div>
                                            <span style="font-size:0.65rem;color:var(--gray-mid)">{s.message_count} msgs</span>
                                            <button class="btn btn-sm" on:click|stopPropagation={() => openChat(s.id)}>Chat</button>
                                            <button class="btn btn-sm" on:click|stopPropagation={() => restartSession(s.id)}>Restart</button>
                                        </div>
                                    {/each}
                                    {#if aSessions.length === 0}
                                        <div style="padding:0.5rem;font-size:0.7rem;color:var(--gray-mid)">No sessions</div>
                                    {/if}
                                </div>
                            {/if}

                            <!-- Actions -->
                            <div class="agent-actions">
                                <button class="btn btn-sm btn-primary" on:click|stopPropagation={() => openDetail(a.name)}>{$_('agents.configure')}</button>
                                {#if a.name !== mainAgent}
                                    <button class="btn btn-sm" on:click|stopPropagation={() => setMainAgent(a.name)}>{$_('agents.set_main')}</button>
                                {/if}
                                <!-- "Sleep" button removed in #552 — sleep is now exclusively
                                     watchdog-driven so the resume handle is preserved and
                                     inbound platform messages can warm-wake the agent. -->
                                <button class="btn-danger-text" on:click|stopPropagation={() => openRetireModal(a.name)}>{$_('agents.retire')}</button>
                            </div>
                        </div>
                    {/each}
                </div>
            {/if}
        </div>
    </div>

    <!-- Retired Agents -->
    {#if retiredCount > 0}
        <div class="section">
            <div class="section-header">
                <div class="section-title" style="color:var(--gray-mid)">{$_('agents.retired')} <span style="font-weight:400">({retiredCount})</span></div>
            </div>
            <div class="section-body">
                <div class="agent-grid">
                    {#each retiredList as a}
                        <div class="agent-card" style="opacity:0.6;background:var(--surface-2)">
                            <div class="agent-name">{a.display_name || a.name}</div>
                            <div class="agent-meta">
                                <span class="badge" style="background:var(--tone-error-bg);color:var(--tone-error-text)">{$_('agents.retired_badge')}</span>
                                <span class="badge badge-model">{a.model}</span>
                                {#if a.role}<span class="badge" style="background:var(--gray-light);color:var(--gray-dark)">{a.role}</span>{/if}
                            </div>
                            <div class="agent-stats">
                                <span>retired {timeAgo(a.retired_at)}</span>
                                <span>created {timeAgo(a.created_at)}</span>
                            </div>
                            <div class="agent-actions">
                                <button class="btn btn-sm btn-success" on:click={() => restoreAgent(a.name)}>{$_('agents.restore')}</button>
                            </div>
                        </div>
                    {/each}
                </div>
            </div>
        </div>
    {/if}

    <!-- Groups -->
    {#if groups.length > 0}
        <div class="section">
            <div class="section-header">
                <div class="section-title">Groups <span style="font-weight:400;color:var(--gray-mid)">({groups.length})</span></div>
                <button class="btn btn-sm" on:click={openGroupModal}>+ New Group</button>
            </div>
            <div class="section-body">
                <div style="display:flex;flex-wrap:wrap;gap:0.5rem;padding:0.8rem">
                    {#each groups as g}
                        <div class="group-chip">
                            <span class="group-name">{g.name}</span>
                            <span class="group-count">{g.members?.length || 0}</span>
                        </div>
                    {/each}
                </div>
            </div>
        </div>
    {/if}

    <!-- Group Modal -->
    <Modal bind:show={groupModalOpen} title="New Group" width="420px" stack={true}>
        <div class="modal-form">
            <div class="form-row">
                <label class="form-label">Group Name</label>
                <input type="text" class="form-input w-full" bind:value={groupName} placeholder="my-group">
            </div>
            <div class="form-row">
                <label class="form-label">Members (comma-separated agent names)</label>
                <input type="text" class="form-input w-full" bind:value={groupMembers} placeholder="barsik, pushok">
            </div>
        </div>
        <div slot="footer" class="inline-spread">
            <button class="btn btn-sm" on:click={() => groupModalOpen = false}>Cancel</button>
            <button class="btn btn-sm btn-primary" on:click={submitGroup}>Create</button>
        </div>
    </Modal>

    <Modal bind:show={retireModalOpen} title={$_('agents.retire_modal_title')} width="420px" stack={true}>
        <div class="modal-form">
            <p class="modal-note">{@html $_('agents.retire_modal_note', { values: { name: `<strong style="color:var(--red)">${pendingRetireAgent}</strong>` } })}</p>
            <div class="form-row">
                <label class="form-label">{$_('agents.retire_confirm_label')}</label>
                <input type="text" class="form-input w-full" bind:value={retireConfirmInput} autocomplete="off" spellcheck="false" placeholder={$_('agents.agent_name_placeholder')}>
            </div>
        </div>
        <div slot="footer" class="inline-spread">
            <button class="btn btn-sm" on:click={closeRetireModal}>{$_('common.cancel')}</button>
            <button class="btn btn-sm btn-confirm-delete" class:ready={retireConfirmInput === pendingRetireAgent} disabled={retireConfirmInput !== pendingRetireAgent} on:click={confirmRetire}>{$_('agents.retire')}</button>
        </div>
    </Modal>

    <Modal bind:show={cronModalOpen} title={$_('agents.cron_modal_title')} width="460px" stack={true}>
        <div class="modal-form">
            <p class="modal-note">{$_('agents.cron_modal_note')}</p>
            <div class="form-row">
                <label class="form-label">{$_('common.name')}</label>
                <input type="text" class="form-input w-full" bind:value={cronName} placeholder="e.g. morning_check" autocomplete="off">
            </div>
            <div class="form-row">
                <label class="form-label">{$_('agents.cron_expression')}</label>
                <input type="text" class="form-input w-full" bind:value={cronExpression} placeholder="e.g. 0 8 * * *">
                <p class="modal-note" style="margin-top:0.4rem">min hour day month weekday — <a href="https://crontab.guru" target="_blank" rel="noreferrer">crontab.guru</a></p>
                {#if cronExpression.trim().split(/\s+/).length === 5}
                    <p style="font-size:0.72rem;color:var(--yellow);margin-top:0.3rem;font-family:var(--font-grotesk)">
                        Preview: {describeCron(cronExpression)}
                    </p>
                {/if}
            </div>
            <div class="form-row">
                <label class="form-label">{$_('agents.cron_prompt')}</label>
                <textarea class="form-input w-full" bind:value={cronPrompt} placeholder={$_('agents.cron_prompt_placeholder')} rows="3"></textarea>
            </div>
            <div class="form-row" style="flex-direction:row;align-items:center;gap:0.5rem">
                <input type="checkbox" id="cronOneShot" bind:checked={cronOneShot} style="width:auto;margin:0">
                <label for="cronOneShot" style="font-size:0.8rem;color:var(--gray-light);cursor:pointer">One-shot — auto-disable after first run</label>
            </div>
        </div>
        <div slot="footer" class="inline-spread">
            <button class="btn btn-sm" on:click={closeCronModal}>{$_('common.cancel')}</button>
            <button class="btn btn-sm btn-primary" disabled={!cronName || !cronExpression} on:click={submitCronJob}>{$_('common.create')}</button>
        </div>
    </Modal>

    <Modal bind:show={mcpModalOpen} title={$_('agents.mcp_modal_title')} width="500px" stack={true}>
        <div class="modal-form">
            <div class="form-row">
                <label class="form-label">{$_('agents.mcp_server_name')}</label>
                <input type="text" class="form-input w-full" bind:value={mcpName} placeholder="e.g. my-server" autocomplete="off">
            </div>
            <div class="form-row">
                <label class="form-label">{$_('common.type')}</label>
                <select class="form-select w-full" bind:value={mcpType}>
                    <option value="stdio">stdio (command)</option>
                    <option value="http">HTTP (URL)</option>
                </select>
            </div>
            {#if mcpType === 'stdio'}
                <div class="form-row">
                    <label class="form-label">{$_('agents.mcp_command')}</label>
                    <input type="text" class="form-input w-full" bind:value={mcpCommand} placeholder="e.g. npx">
                </div>
                <div class="form-row">
                    <label class="form-label">{$_('agents.mcp_args')}</label>
                    <input type="text" class="form-input w-full" bind:value={mcpArgs} placeholder="e.g. -y @anthropic/mcp">
                </div>
            {:else}
                <div class="form-row">
                    <label class="form-label">URL</label>
                    <input type="text" class="form-input w-full" bind:value={mcpUrl} placeholder="e.g. http://localhost:8931/mcp">
                </div>
            {/if}
            <div class="form-row">
                <label class="form-label">{$_('agents.mcp_env_vars')}</label>
                {#each mcpEnvPairs as pair, i (pair)}
                    <div class="inline-spread" style="margin-bottom:0.35rem">
                        <input type="text" class="form-input grow" bind:value={pair.key} placeholder="KEY">
                        <input type="text" class="form-input grow" bind:value={pair.value} placeholder="value">
                        {#if mcpEnvPairs.length > 1}
                            <button class="btn btn-sm" on:click={() => { mcpEnvPairs = mcpEnvPairs.filter((_, j) => j !== i); }}>X</button>
                        {/if}
                    </div>
                {/each}
                <button class="btn btn-sm" on:click={() => { mcpEnvPairs = [...mcpEnvPairs, { key: '', value: '' }]; }}>+ {$_('agents.mcp_env_var')}</button>
            </div>
        </div>
        <div slot="footer" class="inline-spread">
            <button class="btn btn-sm" on:click={() => mcpModalOpen = false}>{$_('common.cancel')}</button>
            <button class="btn btn-sm btn-primary" disabled={!mcpName.trim()} on:click={addMcpServer}>{$_('agents.mcp_add_server')}</button>
        </div>
    </Modal>

    <Modal bind:show={triggerModalOpen} title={$_('agents.trigger_modal_title')} width="480px" stack={true}>
        <div class="modal-form">
            {#if newTriggerWebhookToken}
                <div style="background:var(--tone-success-bg);border-radius:var(--radius-lg);padding:0.75rem 1rem;font-size:0.82rem;color:var(--tone-success-text)">
                    {$_('agents_extra.trigger_webhook_created')}
                    <div style="font-family:var(--font-body);font-size:0.72rem;color:var(--text-muted);margin-top:0.5rem">Token</div>
                    <div style="font-family:var(--font-body);font-size:0.78rem;word-break:break-all;color:var(--text-primary)">{newTriggerWebhookToken}</div>
                    <div style="font-family:var(--font-body);font-size:0.72rem;color:var(--text-muted);margin-top:0.5rem">Webhook URL</div>
                    <div style="font-family:var(--font-body);font-size:0.78rem;word-break:break-all;color:var(--text-primary)">{window.location.origin}/hooks/{newTriggerWebhookToken}</div>
                    <div style="display:flex;gap:0.5rem;margin-top:0.5rem">
                        <button class="btn btn-sm" on:click={() => _copyText(newTriggerWebhookToken)}>Copy Token</button>
                        <button class="btn btn-sm" on:click={() => _copyText(`${window.location.origin}/hooks/${newTriggerWebhookToken}`)}>Copy URL</button>
                    </div>
                    <div style="font-size:0.7rem;color:var(--tone-warning-text,#d97706);margin-top:0.5rem"><span class="material-symbols-outlined" style="font-size:0.9rem;vertical-align:middle">warning</span> Save this now — you won't be able to see it again. You can rotate for a new token later.</div>
                </div>
            {:else}
                <div class="form-row">
                    <label class="form-label">{$_('agents_extra.trigger_type_label')}</label>
                    <select class="form-select w-full" bind:value={newTriggerType}>
                        <option value="webhook">{$_('agents_extra.trigger_webhook_option')}</option>
                        <option value="url">{$_('agents_extra.trigger_url_option')}</option>
                        <option value="file">{$_('agents_extra.trigger_file_option')}</option>
                    </select>
                </div>
                <div class="form-row">
                    <label class="form-label">{$_('agents_extra.trigger_name_label')}</label>
                    <input type="text" class="form-input w-full" bind:value={newTriggerName} placeholder={$_('agents_extra.trigger_name_placeholder')}>
                </div>
                {#if newTriggerType === 'url'}
                    <div class="form-row">
                        <label class="form-label">{$_('agents_extra.trigger_url_label')}</label>
                        <input type="url" class="form-input w-full" bind:value={newTriggerUrl} placeholder={$_('agents_extra.trigger_url_placeholder')}>
                    </div>
                    <div class="form-row">
                        <label class="form-label">{$_('agents_extra.trigger_method_label')}</label>
                        <select class="form-select w-full" bind:value={newTriggerMethod}>
                            <option value="GET">GET</option>
                            <option value="POST">POST</option>
                        </select>
                    </div>
                    <div class="form-row">
                        <label class="form-label">{$_('agents_extra.trigger_condition_label')}</label>
                        <select class="form-select w-full" bind:value={newTriggerCondition}>
                            <option value="status_changed">{$_('agents_extra.trigger_condition_status_changed')}</option>
                            <option value="status_is">{$_('agents_extra.trigger_condition_status_is')}</option>
                            <option value="body_contains">{$_('agents_extra.trigger_condition_body_contains')}</option>
                            <option value="json_field_equals">{$_('agents_extra.trigger_condition_json_equals')}</option>
                            <option value="json_field_changed">{$_('agents_extra.trigger_condition_json_changed')}</option>
                        </select>
                    </div>
                    <div class="form-row">
                        <label class="form-label">{$_('agents_extra.trigger_interval_label')}</label>
                        <input type="number" class="form-input w-full" bind:value={newTriggerInterval} min="30">
                    </div>
                {/if}
                {#if newTriggerType === 'file'}
                    <div class="form-row">
                        <label class="form-label">{$_('agents_extra.trigger_file_path_label')}</label>
                        <input type="text" class="form-input w-full" bind:value={newTriggerFilePath} placeholder={$_('agents_extra.trigger_file_placeholder')}>
                    </div>
                    <div class="form-row">
                        <label class="form-label">{$_('agents_extra.trigger_interval_label')}</label>
                        <input type="number" class="form-input w-full" bind:value={newTriggerInterval} min="10">
                    </div>
                {/if}
                <div class="form-row">
                    <label class="form-label">{$_('agents_extra.trigger_prompt_label')}</label>
                    <textarea class="form-input w-full" bind:value={newTriggerPrompt} rows="3" placeholder="Wake message sent to agent. Use {'{{body.field}}'} for URL/webhook data."></textarea>
                </div>
            {/if}
        </div>
        <div slot="footer" class="inline-spread">
            <button class="btn" on:click={() => triggerModalOpen = false}>
                {newTriggerWebhookToken ? $_('common.close') : $_('common.cancel')}
            </button>
            {#if !newTriggerWebhookToken}
                <button class="btn btn-primary" on:click={createTrigger} disabled={creatingTrigger}>
                    {creatingTrigger ? $_('agents.trigger_creating') : $_('agents.trigger_create')}
                </button>
            {/if}
        </div>
    </Modal>

    <!-- Agent Detail Modal -->
    <Modal bind:show={detailOpen} title="" maxWidth="900px" flush={true} contentClass="detail-modal">
        <div slot="header" class="detail-modal-header">
            <div class="modal-title">{$_('agents.agent_label')}: {detailName} {#if currentAgent === mainAgent}<span style="font-size:0.75rem;color:var(--tone-warning-text);background:var(--tone-warning-bg);padding:0.15rem 0.5rem;border-radius:var(--radius-lg);margin-left:0.5rem;vertical-align:middle">[*] {$_('agents.main_agent_badge')}</span>{/if}</div>
        </div>
            <!-- Compact metadata row -->
            <div style="padding:0.8rem 1.5rem;display:flex;flex-wrap:wrap;gap:0.8rem 1.5rem;align-items:center;background:var(--surface-2);border-radius:var(--radius-lg);font-family:var(--font-grotesk);font-size:0.8rem">
                <span><span style="color:var(--gray-mid)">{$_('agents.meta_model')}:</span> {detailModel}</span>
                <span><span style="color:var(--gray-mid)">{$_('agents.meta_perm')}:</span> {detailPermission}</span>
                <span><span style="color:var(--gray-mid)">{$_('agents.meta_max')}:</span> {detailMaxSessions}</span>
                <span><span style="color:var(--gray-mid)">{$_('agents.meta_effort')}:</span> {thinkingEffort}</span>
                <span><span style="color:var(--gray-mid)">{$_('agents.meta_groups')}:</span> {detailGroups}</span>
                <span style="display:flex;gap:0.3rem;align-items:center;flex:1;min-width:200px">
                    <span style="color:var(--gray-mid)">{$_('agents.meta_dir')}:</span>
                    <input type="text" class="form-input" bind:value={detailWorkingDir} style="font-size:0.8rem;flex:1;padding:0.2rem 0.4rem">
                    <button class="btn btn-sm" on:click={saveWorkingDir}>{$_('common.save')}</button>
                </span>
            </div>

            <!-- Tab Bar -->
            <div class="detail-tabs">
                {#each tabs as tab}
                    <button class="detail-tab" class:active={activeTab === tab.id} on:click={() => activeTab = tab.id}>
                        {$_(`agents.tab_${tab.id}`)}
                        {#if dirtyTabs.has(tab.id)}<span class="dirty-dot"></span>{/if}
                    </button>
                {/each}
            </div>

            {#if activeTab === 'identity'}
            <!-- CLAUDE.md Editor -->
            <div style="background:var(--surface-1);border-radius:var(--radius-lg);margin:0.5rem 0">
                <div style="padding:0.6rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg) var(--radius-lg) 0 0;display:flex;justify-content:space-between;align-items:center">
                    <div style="display:flex;align-items:center;gap:0.6rem">
                        <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700;text-transform:uppercase">CLAUDE.MD</span>
                        {#if claudeMdDirty}<span style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--accent);font-weight:700">{$_('common.unsaved')}</span>{/if}
                    </div>
                    <div style="display:flex;gap:0.3rem">
                        <button class="btn btn-sm btn-primary" on:click={saveClaudeMd} disabled={!claudeMdDirty}>{$_('common.save')}</button>
                    </div>
                </div>
                <textarea class="form-input" bind:value={claudeMdContent} rows="20" style="margin:0;border:none;width:100%;font-family:var(--font-grotesk);font-size:0.8rem;line-height:1.5;resize:vertical;padding:0.8rem 1.5rem;background:var(--input-bg);border-radius:0 0 var(--radius-lg) var(--radius-lg)" placeholder="Agent's full CLAUDE.md — identity, boundaries, directives, everything..."></textarea>
            </div>

            <!-- Directives -->
            <div style="padding:1rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg);margin-top:0.5rem">
                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.8rem">
                    <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700;text-transform:uppercase">{$_('agents.directives')}</span>
                </div>
                <div style="display:flex;gap:0.5rem;align-items:center">
                    <input type="text" class="form-input" bind:value={newDirective} placeholder={$_('agents.directive_placeholder')} style="flex:1">
                    <input type="number" class="form-input" bind:value={newDirectivePriority} placeholder={$_('agents.priority')} style="width:80px">
                    <button class="btn btn-primary" on:click={addDirective}>{$_('common.add')}</button>
                </div>
            </div>
            <div>
                {#if directives.length === 0}
                    <div class="empty">{$_('agents.no_directives')}</div>
                {:else}
                    {#each directives as d}
                        <div class="directive-item" class:directive-inactive={!d.active}>
                            <span class="directive-priority">{d.priority}</span>
                            <span class="directive-text">{d.directive}</span>
                            <button class="btn btn-sm" on:click={() => toggleDirective(d.id, !d.active)}>{d.active ? $_('common.disable') : $_('common.enable')}</button>
                            <button class="btn btn-sm btn-danger" on:click={() => removeDirective(d.id)}>X</button>
                        </div>
                    {/each}
                {/if}
            </div>

            {/if}<!-- end identity tab -->

            {#if activeTab === 'connections'}
            <!-- Connections: Bot Tokens, Users (approved + pending), Group Chats -->

            <!-- Bot Tokens -->
            <SectionHeader title={$_('agents.bot_tokens')} variant="detail" />
            <div style="padding:0.75rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg);margin-top:0.5rem">
                <div style="display:flex;gap:0.5rem;align-items:center;flex-wrap:wrap">
                    <select class="form-select" bind:value={tokenPlatform} style="width:130px">
                        <option value="telegram">Telegram</option>
                        <option value="discord">Discord</option>
                        <option value="slack">Slack</option>
                    </select>
                    {#if platformBotTokens.length > 0}
                        <select class="form-select" bind:value={tokenRefId} on:change={() => { const isGlobal = tokenRefId !== '__manual__'; if (isGlobal) tokenValue = ''; }} style="flex:1;min-width:160px">
                            <option value="">Select token...</option>
                            {#each platformBotTokens as bt}
                                <option value={bt.id}>{bt.name}</option>
                            {/each}
                            <option value="__manual__">Enter manually...</option>
                        </select>
                    {/if}
                    {#if tokenRefId === '__manual__' || platformBotTokens.length === 0}
                        <input type="password" class="form-input" bind:value={tokenValue} placeholder={$_('agents.bot_token_placeholder')} style="flex:1;min-width:120px">
                    {/if}
                    <button class="btn btn-primary" on:click={setToken}>{$_('common.set')}</button>
                </div>
            </div>
            <div>
                {#if tokens.length === 0}
                    <div class="empty">{$_('agents.no_tokens')}</div>
                {:else}
                    {#each tokens as t}
                        <div class="token-item">
                            <StatusBadge variant="model" label={t.platform} />
                            {#if t.token_ref}
                                {@const refName = globalBotTokens.find(bt => bt.id === t.token_ref)?.name || t.token_ref}
                                <StatusBadge status="on" label={refName} />
                            {:else}
                                <StatusBadge status={t.token_set ? 'on' : 'off'} label={t.token_set ? $_('agents.token_set') : $_('agents.token_missing')} />
                            {/if}
                            <StatusBadge status={t.enabled ? 'on' : 'off'} label={t.enabled ? $_('common.enabled') : $_('common.disabled')} />
                            <span style="flex:1"></span>
                            <button class="btn btn-sm btn-danger" on:click={() => removeToken(t.platform)}>{$_('agents_extra.bot_token_remove')}</button>
                        </div>
                    {/each}
                {/if}
            </div>

            <SectionHeader title={'Slack · ' + $_('agents.mention_only_channels')} variant="detail" />
            <div style="padding:0.75rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg)">
                <p style="font-size:0.85rem;color:var(--text-secondary)">{$_('agents.mention_only_help')}</p>
                {#if mentionLoading}<p>{$_('common.loading')}</p>{/if}
                {#if mentionError}<p role="alert" style="color:var(--tone-danger-text)">{mentionError}</p>{/if}
                {#each mentionChannels as channel}
                    <div style="display:flex;gap:0.5rem;align-items:center;margin-bottom:0.4rem">
                        <code style="flex:1">{channel}</code>
                        <button class="btn btn-sm btn-danger" disabled={mentionSaving} on:click={() => mentionChannels = mentionChannels.filter(value => value !== channel)}>{$_('agents.mention_only_remove')}</button>
                    </div>
                {/each}
                <div style="display:flex;gap:0.5rem;flex-wrap:wrap;align-items:center">
                    <input class="form-input" type="text" bind:value={mentionChannelInput} aria-label={$_('agents.mention_only_channel_id')} placeholder={$_('agents.mention_only_channel_id')} disabled={!mentionLoaded || mentionLoading || mentionSaving} style="flex:1;min-width:160px">
                    <button class="btn" on:click={addMentionChannel} disabled={!mentionLoaded || mentionLoading || mentionSaving || !mentionChannelInput.trim()}>{$_('common.add')}</button>
                    <button class="btn btn-primary" on:click={saveMentionChannels} disabled={!mentionLoaded || mentionLoading || mentionSaving}>{$_('common.save')}</button>
                </div>
            </div>

            <!-- Users (approved + pending merged) -->
            <SectionHeader title={$_('agents.users')} variant="detail" style="margin-top:0.5rem">
                <svelte:fragment slot="actions">
                    {#if pendingUserCount > 0}<span class="badge" style="background:var(--tone-warning-bg);color:var(--tone-warning-text)">{$_('agents.pending_count', { values: { count: pendingUserCount } })}</span>{/if}
                </svelte:fragment>
            </SectionHeader>
            <div style="padding:0.75rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg);margin-top:0.5rem">
                <div style="display:flex;gap:0.5rem;align-items:center;flex-wrap:wrap">
                    <input type="text" class="form-input" bind:value={newUserChatId} placeholder={$_('agents.chat_id')} style="width:130px">
                    <input type="text" class="form-input" bind:value={newUserName} placeholder={$_('agents.display_name_optional')} style="flex:1;min-width:120px">
                    <button class="btn btn-primary" on:click={approveUser}>{$_('agents.approve')}</button>
                </div>
            </div>
            <div>
                <!-- Pending users first (with yellow badge) -->
                {#each Object.entries(pendingMessages) as [chatId, msgs]}
                    <div class="token-item" style="flex-direction:column;align-items:flex-start;gap:0.5rem">
                        <div style="display:flex;width:100%;align-items:center;gap:0.5rem">
                            <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700">{msgs[0]?.sender_name || chatId}</span>
                            <span style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid)">{chatId}</span>
                            <span class="badge" style="background:var(--tone-warning-bg);color:var(--tone-warning-text)">{$_('agents_extra.pending_badge')}</span>
                            <span class="badge badge-model">{msgs.length} msg{msgs.length > 1 ? 's' : ''}</span>
                            <span style="flex:1"></span>
                            <button class="btn btn-sm btn-success" on:click={() => approveAndDeliver(chatId, msgs[0]?.sender_name)}>{$_('agents.approve')}</button>
                            <button class="btn btn-sm btn-danger" on:click={() => denyPendingUser(chatId)}>{$_('agents.deny')}</button>
                        </div>
                        <div style="font-family:var(--font-grotesk);font-size:0.75rem;color:var(--gray-mid);padding-left:0.5rem;max-height:3rem;overflow:hidden">
                            {msgs[0]?.content?.slice(0, 150)}{msgs[0]?.content?.length > 150 ? '...' : ''}
                        </div>
                    </div>
                {/each}
                <!-- Approved users -->
                {#if approvedUsers.length === 0 && pendingUserCount === 0}
                    <div class="empty">{$_('agents.no_users')}</div>
                {:else}
                    {#each approvedUsers as u}
                        <div class="token-item">
                            <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700">{u.display_name || u.chat_id}</span>
                            {#if u.display_name}<span style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid)">{u.chat_id}</span>{/if}
                            {#if u.status === 'approved'}
                                <span class="badge" style="background:var(--tone-success-bg);color:var(--tone-success-text)">{$_('agents.approved')}</span>
                            {:else if u.status === 'denied'}
                                <span class="badge badge-off">{$_('agents.denied')}</span>
                            {:else}
                                <span class="badge badge-model">{u.status}</span>
                            {/if}
                            {#if u.timezone}<span style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid)">{u.timezone}</span>{/if}
                            {#if streamingSessions.length > 1}
                            <select style="font-family:var(--font-grotesk);font-size:0.75rem;padding:0.15rem 0.3rem;border:none;border-radius:var(--radius-lg);background:var(--input-bg)"
                                value={channelSessions[u.chat_id] || 'main'}
                                on:change={(e) => setChannelSession(u.chat_id, e.target.value)}>
                                <option value="main">main</option>
                                {#each streamingSessions.filter(s => s.label !== 'main') as ss}
                                    <option value={ss.label}>{ss.label}</option>
                                {/each}
                            </select>
                            {/if}
                            <span style="flex:1"></span>
                            <button class="btn btn-sm" on:click={() => { const tz = prompt('Timezone (IANA):', u.timezone || 'America/Los_Angeles'); if (tz !== null) { api('PUT', `/agents/${currentAgent}/approved-users/${u.chat_id}/timezone?timezone=${encodeURIComponent(tz)}`).then(() => { toast('Timezone set'); loadApprovedUsers(); }); } }}>TZ</button>
                            {#if u.status === 'denied'}
                                <button class="btn btn-sm btn-success" on:click={() => { api('POST', `/agents/${currentAgent}/approved-users`, { chat_id: u.chat_id, display_name: u.display_name }).then(() => { toast('User approved'); loadApprovedUsers(); }); }}>{$_('agents.approve')}</button>
                            {:else}
                                <button class="btn btn-sm" on:click={() => denyUser(u.chat_id)}>{$_('agents.deny')}</button>
                            {/if}
                            <button class="btn btn-sm btn-danger" on:click={() => revokeUser(u.chat_id)}>{$_('agents.revoke')}</button>
                        </div>
                    {/each}
                {/if}
            </div>

            <!-- Group Chats -->
            {#if groupChats.length > 0}
            <SectionHeader title={$_('agents.group_chats')} variant="detail" style="margin-top:0.5rem">
                <span slot="actions" class="badge">{groupChats.length}</span>
            </SectionHeader>
            <div>
                {#each groupChats as gc}
                    <div class="token-item">
                        <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700">{gc.alias || gc.chat_title || gc.chat_id}</span>
                        {#if gc.alias}<span style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid)">{gc.chat_title}</span>{/if}
                        <span style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid)">{gc.chat_type}</span>
                        {#if gc.member_count > 0}<span style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid)">{$_('agents_extra.group_members', { values: { count: gc.member_count } })}</span>{/if}
                        <select style="font-family:var(--font-grotesk);font-size:0.75rem;padding:0.15rem 0.3rem;border:none;border-radius:var(--radius-lg);background:var(--input-bg)"
                            value={channelSessions[gc.chat_id] || 'main'}
                            on:change={(e) => setChannelSession(gc.chat_id, e.target.value)}>
                            <option value="main">main</option>
                            {#each streamingSessions.filter(s => s.label !== 'main') as ss}
                                <option value={ss.label}>{ss.label}</option>
                            {/each}
                        </select>
                        <span style="flex:1"></span>
                        <button class="btn btn-sm" on:click={() => { const alias = prompt('Set alias:', gc.alias || ''); if (alias !== null) setGroupAlias(gc.chat_id, alias); }}>{$_('agents_extra.group_alias_btn')}</button>
                        <button class="btn btn-sm btn-danger" on:click={() => deactivateGroup(gc.chat_id)}>{$_('agents_extra.group_leave_btn')}</button>
                    </div>
                {/each}
            </div>
            {/if}
            {/if}<!-- end connections tab -->

            {#if activeTab === 'model'}
            <!-- Model Provider -->
            <SectionHeader title={$_('agents.model_provider')} variant="detail">
                <svelte:fragment slot="actions">
                    {#if providerDirty}<button class="btn btn-sm btn-primary" on:click={saveProvider}>{$_('common.save')}</button>{/if}
                </svelte:fragment>
            </SectionHeader>
            <div style="margin-top:0.5rem">
                <ProviderConfig
                    mode="agent"
                    bind:providerUrl
                    bind:providerKey
                    bind:providerModel
                    bind:providerPreset
                    bind:providerRef
                    bind:dirty={providerDirty}
                    {globalProviders}
                    on:change={() => providerDirty = true}
                />
                {#if providerKeySet && !providerKey && !providerRef && providerUrl}
                    <div style="font-size:0.75rem;color:var(--gray-mid);padding:0.35rem 1.5rem 0">API key (saved) - leave blank to keep it</div>
                {/if}
            </div>

            {#if providerRef}
                {@const refProvider = globalProviders.find(p => p.id === providerRef)}
                {#if refProvider}
                <div style="padding:0.6rem 1rem;background:var(--tone-info-bg,#1e3a5f);border-radius:var(--radius-lg);margin-top:0.5rem;font-size:0.78rem;color:var(--tone-info-text,#93c5fd);display:flex;align-items:center;gap:0.5rem">
                    <span class="material-symbols-outlined" style="font-size:1rem">link</span>
                    <span>{$_('agents_extra.provider_using_global')} <strong>{refProvider.name}</strong>{refProvider.provider_model ? ' · ' + refProvider.provider_model : ''}</span>
                    <span style="color:var(--gray-mid);font-size:0.7rem;margin-left:auto">{$_('agents_extra.provider_change_hint')}</span>
                </div>
                {/if}
            {/if}

            {#if !detailIsCodex}
            <!-- Fallback Model -->
            <SectionHeader title={$_('agents_extra.fallback_model_label')} variant="detail" style="margin-top:0.5rem">
                <svelte:fragment slot="actions">
                    {#if fallbackModelDirty && fallbackModel.trim()}<button class="btn btn-sm btn-primary" on:click={saveFallbackModel}>{$_('common.save')}</button>{/if}
                </svelte:fragment>
            </SectionHeader>
            <div style="padding:1rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg);margin-top:0.5rem">
                <div style="display:flex;gap:0.5rem;flex-wrap:wrap">
                    <select class="form-select" aria-label={$_('agents_extra.fallback_model_label')} style="flex:1;min-width:140px"
                        value={fallbackModelOther ? '__other__' : fallbackModel}
                        on:change={e => {
                            fallbackModelOther = e.currentTarget.value === '__other__';
                            fallbackModel = fallbackModelOther ? '' : e.currentTarget.value;
                            fallbackModelDirty = true;
                        }}>
                        <option value="auto">{$_('agents_extra.fallback_model_auto')}</option>
                        <option value="off">{$_('agents_extra.fallback_model_off')}</option>
                        {#each anthropicModels as m}
                            <option value={m.model_id}>{m.display_name}</option>
                        {/each}
                        <option value="__other__">{$_('agents_extra.fallback_model_other')}</option>
                    </select>
                    {#if fallbackModelOther}
                        <input type="text" class="form-input" bind:value={fallbackModel} on:input={() => fallbackModelDirty = true}
                            aria-label={$_('agents_extra.fallback_model_other')} placeholder="model-id" style="flex:1;min-width:140px">
                    {/if}
                </div>
                <div style="font-size:0.75rem;color:var(--gray-mid);margin-top:0.5rem">{$_('agents_extra.fallback_model_hint')}</div>
            </div>
            {/if}

            <!-- Thinking Effort -->
            <SectionHeader title={$_('agents_extra.effort_label')} variant="detail" style="margin-top:0.5rem">
                <svelte:fragment slot="actions">
                    {#if thinkingEffortDirty}<button class="btn btn-sm btn-primary" on:click={saveThinkingEffort}>Save</button>{/if}
                </svelte:fragment>
            </SectionHeader>
            <div style="padding:1rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg);margin-top:0.5rem">
                <div style="display:flex;gap:0.5rem;flex-wrap:wrap">
                    {#each [['low','Low'],['medium','Medium'],['high','High'],['xhigh','XHigh'],['max','Max'],['ultracode','Ultracode']] as [val, label]}
                        <button class="btn btn-sm" class:btn-primary={thinkingEffort === val}
                            on:click={() => { thinkingEffort = val; thinkingEffortDirty = true; }}>
                            {label}
                        </button>
                    {/each}
                </div>
                <div style="font-size:0.75rem;color:var(--gray-mid);margin-top:0.5rem">
                    Controls how deeply the model reasons. Higher = slower but more thorough.
                    <strong>Ultracode</strong> = xhigh reasoning + workflow-by-default orchestration
                    (best for heavy, multi-step jobs; needs an xhigh-capable model).
                </div>
            </div>
            {/if}<!-- end model tab -->

            {#if activeTab === 'behavior'}
            <!-- Voice Config -->
            <SectionHeader title={$_('agents.voice')} variant="detail">
                <svelte:fragment slot="actions">
                    {#if voiceDirty}<button class="btn btn-sm btn-primary" on:click={saveVoiceConfig}>{$_('common.save')}</button>{/if}
                </svelte:fragment>
            </SectionHeader>
            <div style="padding:1rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg);margin-top:0.5rem">
                <div style="margin-top:0;display:flex;flex-direction:column;gap:0.8rem">
                    <label style="display:flex;align-items:center;gap:0.5rem;font-family:var(--font-grotesk);font-size:0.8rem;cursor:pointer">
                        <input type="checkbox" bind:checked={voiceReply} on:change={() => voiceDirty = true}> {$_('agents_extra.auto_reply_voice')}
                    </label>
                    {#if voiceReply}
                    <div style="display:flex;gap:1rem;flex-wrap:wrap">
                        <FormField label={$_('agents_extra.tts_provider_label')} style="flex:1;min-width:140px">
                            <select class="form-select" bind:value={ttsProvider} on:change={() => voiceDirty = true} style="width:100%">
                                <option value="openai">OpenAI</option>
                                <option value="elevenlabs">ElevenLabs</option>
                                <option value="deepgram">Deepgram</option>
                            </select>
                        </FormField>
                        <FormField label={$_('agents_extra.voice_label')} style="flex:1;min-width:140px">
                            {#if ttsProvider === 'openai'}
                                <select class="form-select" bind:value={ttsVoice} on:change={() => voiceDirty = true} style="width:100%">
                                    <option value="">Default</option>
                                    <option value="alloy">Alloy</option>
                                    <option value="ash">Ash</option>
                                    <option value="coral">Coral</option>
                                    <option value="echo">Echo</option>
                                    <option value="fable">Fable</option>
                                    <option value="nova">Nova</option>
                                    <option value="onyx">Onyx</option>
                                    <option value="sage">Sage</option>
                                    <option value="shimmer">Shimmer</option>
                                </select>
                            {:else if ttsProvider === 'elevenlabs'}
                                <input type="text" class="form-input" bind:value={ttsVoice} on:input={() => voiceDirty = true} placeholder="ElevenLabs Voice ID" style="width:100%">
                            {:else}
                                <select class="form-select" bind:value={ttsVoice} on:change={() => voiceDirty = true} style="width:100%">
                                    <option value="">Default</option>
                                    <option value="aura-asteria-en">Asteria (F)</option>
                                    <option value="aura-luna-en">Luna (F)</option>
                                    <option value="aura-stella-en">Stella (F)</option>
                                    <option value="aura-athena-en">Athena (F)</option>
                                    <option value="aura-hera-en">Hera (F)</option>
                                    <option value="aura-orion-en">Orion (M)</option>
                                    <option value="aura-arcas-en">Arcas (M)</option>
                                    <option value="aura-perseus-en">Perseus (M)</option>
                                    <option value="aura-angus-en">Angus (M)</option>
                                    <option value="aura-orpheus-en">Orpheus (M)</option>
                                    <option value="aura-helios-en">Helios (M)</option>
                                    <option value="aura-zeus-en">Zeus (M)</option>
                                </select>
                            {/if}
                        </FormField>
                        <FormField label={$_('agents_extra.model_label')} style="flex:1;min-width:140px">
                            {#if ttsProvider === 'openai'}
                                <select class="form-select" bind:value={ttsModel} on:change={() => voiceDirty = true} style="width:100%">
                                    <option value="">Default (tts-1)</option>
                                    <option value="tts-1">TTS-1</option>
                                    <option value="tts-1-hd">TTS-1 HD</option>
                                    <option value="gpt-4o-mini-tts">GPT-4o Mini TTS</option>
                                </select>
                            {:else if ttsProvider === 'elevenlabs'}
                                <select class="form-select" bind:value={ttsModel} on:change={() => voiceDirty = true} style="width:100%">
                                    <option value="">Default (Flash v2.5)</option>
                                    <option value="eleven_v3">Eleven v3 (Best)</option>
                                    <option value="eleven_multilingual_v2">Multilingual v2</option>
                                    <option value="eleven_flash_v2_5">Flash v2.5 (Fast)</option>
                                    <option value="eleven_flash_v2">Flash v2 (EN only)</option>
                                    <option value="eleven_turbo_v2_5">Turbo v2.5</option>
                                    <option value="eleven_turbo_v2">Turbo v2</option>
                                </select>
                            {:else}
                                <input type="text" class="form-input" bind:value={ttsModel} on:input={() => voiceDirty = true} placeholder="Model ID" style="width:100%">
                            {/if}
                        </FormField>
                    </div>
                    <div style="display:flex;gap:1rem;flex-wrap:wrap">
                        <FormField label={$_('agents_extra.transcription_provider_label')} style="min-width:140px">
                            <select class="form-select" bind:value={transcribeProvider} on:change={() => voiceDirty = true}>
                                <option value="openai">OpenAI Whisper</option>
                                <option value="deepgram">Deepgram Nova</option>
                            </select>
                        </FormField>
                    </div>
                    {/if}
                </div>
            </div>

            <!-- Dreaming Config -->
            <SectionHeader title={$_('agents.dreaming')} variant="detail" style="margin-top:0.5rem">
                <svelte:fragment slot="actions">
                    {#if dreamDirty}<button class="btn btn-sm btn-primary" on:click={saveDreamConfig}>{$_('common.save')}</button>{/if}
                </svelte:fragment>
            </SectionHeader>
            <div style="padding:1rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg);margin-top:0.5rem">
                <div style="display:flex;flex-direction:column;gap:0.8rem">
                    <label style="display:flex;align-items:center;gap:0.5rem;font-family:var(--font-grotesk);font-size:0.8rem;cursor:pointer">
                        <input type="checkbox" bind:checked={dreamEnabled} on:change={() => dreamDirty = true}> {$_('agents_extra.dream_enable_label')}
                    </label>
                    <label style="display:flex;align-items:center;gap:0.5rem;font-family:var(--font-grotesk);font-size:0.8rem;cursor:pointer">
                        <input type="checkbox" bind:checked={dreamNotify} on:change={() => dreamDirty = true}> {$_('agents_extra.dream_notify_label')}
                    </label>
                    {#if dreamEnabled}
                    <div style="display:flex;gap:1rem;flex-wrap:wrap">
                        <FormField label={$_('agents_extra.dream_schedule_label')} style="flex:1;min-width:140px">
                            <input type="text" class="form-input" bind:value={dreamSchedule} on:input={() => dreamDirty = true} placeholder="0 3 * * *" style="width:100%">
                        </FormField>
                        <FormField label={$_('agents_extra.dream_timezone_label')} style="flex:1;min-width:140px">
                            <TimezoneSelect bind:value={dreamTimezone} on:change={() => dreamDirty = true} style="width:100%" />
                        </FormField>
                        <FormField label={$_('agents_extra.dream_model_label')} style="flex:1;min-width:140px">
                            <select class="form-select" bind:value={dreamModel} on:change={() => dreamDirty = true} style="width:100%">
                                <option value="">{$_('agents_extra.dream_model_default')}</option>
                                {#each (anthropicModels.length ? anthropicModels : [{model_id:'claude-opus-4-6',display_name:'Opus 4.6'},{model_id:'claude-sonnet-4-6',display_name:'Sonnet 4.6'},{model_id:'claude-haiku-4-5',display_name:'Haiku 4.5'}]) as m}
                                    <option value={m.model_id}>{m.display_name}</option>
                                {/each}
                            </select>
                        </FormField>
                    </div>
                    {/if}
                </div>
            </div>

            {/if}<!-- end behavior tab -->

            {#if activeTab === 'tools'}
            <!-- Skills -->
            <div style="padding:1rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg);margin-top:0.5rem">
                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.5rem">
                    <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700;text-transform:uppercase">{$_('agents.skills')}</span>
                    <div style="display:flex;gap:0.4rem;align-items:center">
                        <a href="https://github.com/anthropics/skills" target="_blank" rel="noopener" class="btn btn-sm" style="font-size:0.7rem">{$_('agents_extra.browse_community')}</a>
                        <button class="btn btn-sm btn-primary" on:click={() => createSkillOpen = !createSkillOpen}>+ {$_('agents_extra.create_skill_btn')}</button>
                        {#if skillsPendingApply}
                            <button class="btn btn-sm" style="background:var(--accent);color:#fff" on:click={applySkills}>{$_('agents.apply_restart')}</button>
                        {/if}
                    </div>
                </div>
                <div style="display:flex;gap:0.4rem;align-items:center;margin-top:0.5rem">
                    <input type="text" bind:value={gitSkillUrl} placeholder="https://github.com/org/skill-name" style="flex:1;font-family:var(--font-grotesk);font-size:0.8rem;padding:0.35rem 0.5rem;border:none;border-radius:var(--radius-lg);background:var(--input-bg)">
                    <button class="btn btn-sm btn-primary" on:click={installSkillFromGit} disabled={gitSkillLoading}>
                        {gitSkillLoading ? $_('agents.skill_cloning') : $_('agents.skill_install_git')}
                    </button>
                </div>
                {#if skillsPendingApply}
                    <div style="background:var(--tone-warning-bg, #fff3cd);border:none;border-radius:var(--radius-lg);padding:0.5rem 0.8rem;font-size:0.75rem;margin-top:0.5rem">
                        {$_('agents.skill_pending_note')}
                    </div>
                {/if}
            </div>
            <!-- Create Skill from SKILL.md -->
            {#if createSkillOpen}
                <div style="padding:1rem 1.5rem;background:var(--surface-1);border-radius:var(--radius-lg);margin-top:0.5rem">
                    <div style="font-size:0.75rem;font-weight:600;margin-bottom:0.5rem">{$_('agents_extra.create_skill_md_title')}</div>
                    <p style="font-size:0.75rem;color:var(--gray-mid);margin:0 0 0.5rem 0">
                        {$_('agents_extra.create_skill_md_desc')}
                    </p>
                    <textarea bind:value={newSkillMd} rows="12" style="width:100%;font-family:var(--font-grotesk);font-size:0.8rem;padding:0.5rem;border:none;border-radius:var(--radius-lg);background:var(--input-bg);resize:vertical"></textarea>
                    <div style="display:flex;gap:0.5rem;margin-top:0.5rem">
                        <button class="btn btn-primary" on:click={createSkillFromMd}>{$_('agents_extra.create_assign_btn')}</button>
                        <button class="btn" on:click={() => createSkillOpen = false}>{$_('common.cancel')}</button>
                    </div>
                </div>
            {/if}
            <div>
                {#if visibleSkills.length === 0 && !showCoreSkills}
                    <div style="padding:0.8rem 1.5rem;font-size:0.8rem;color:var(--gray-mid)">
                        {$_('agents_extra.no_custom_skills')}
                        {#if agentSkills.length > 0}
                            <button style="background:none;border:none;color:var(--accent);cursor:pointer;font-size:0.75rem;text-decoration:underline;padding:0" on:click={() => showCoreSkills = true}>
                                {$_('agents_extra.show_default_skills', { values: { count: agentSkills.length, plural: agentSkills.length !== 1 ? 's' : '' } })}
                            </button>
                        {/if}
                    </div>
                {:else}
                    {#each visibleSkills as s}
                        <div class="token-item" style={!s.effective_enabled ? 'opacity:0.5' : ''}>
                            <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700">{s.name}</span>
                            <span class="badge" style="background:var(--tone-neutral-bg);color:var(--tone-neutral-text);font-size:0.65rem;padding:0.1rem 0.4rem;border-radius:3px">{s.category}</span>
                            {#if s.assigned_by === 'shared'}
                                <span class="badge badge-on" style="font-size:0.65rem">{$_('agents_extra.shared_badge')}</span>
                            {:else if s.assigned_by !== 'system'}
                                <span class="badge" style="font-size:0.65rem;background:var(--surface-3)">{s.assigned_by}</span>
                            {/if}
                            {#if s.description}
                                <span style="color:var(--gray-mid);font-size:0.75rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:300px">{s.description}</span>
                            {/if}
                            <span style="flex:1"></span>
                            {#if s.category !== 'core'}
                                <button class="btn btn-sm" on:click={() => toggleAgentSkill(s.name, !s.effective_enabled)}>
                                    {s.effective_enabled ? $_('common.disable') : $_('common.enable')}
                                </button>
                            {/if}
                            {#if s.assigned_by !== 'shared' && s.category !== 'core'}
                                <button class="btn btn-sm btn-danger" on:click={() => removeAgentSkill(s.name)}>X</button>
                            {/if}
                        </div>
                    {/each}
                    {#if !showCoreSkills && coreSkillCount > 0}
                        <div style="padding:0.4rem 1.5rem">
                            <button style="background:none;border:none;color:var(--gray-mid);cursor:pointer;font-size:0.7rem;text-decoration:underline;padding:0" on:click={() => showCoreSkills = true}>
                                {$_('agents_extra.default_skills_always_on', { values: { count: coreSkillCount } })}
                            </button>
                        </div>
                    {:else if showCoreSkills}
                        <div style="padding:0.4rem 1.5rem">
                            <button style="background:none;border:none;color:var(--gray-mid);cursor:pointer;font-size:0.7rem;text-decoration:underline;padding:0" on:click={() => showCoreSkills = false}>
                                {$_('agents_extra.hide_default_skills')}
                            </button>
                        </div>
                    {/if}
                {/if}
            </div>
            <!-- Available Skills -->
            {#if availableSkills.length > 0}
                <div style="padding:0.8rem 1.5rem;background:var(--surface-1);border-radius:var(--radius-lg);margin-top:0.5rem">
                    <div style="font-size:0.75rem;font-weight:600;margin-bottom:0.5rem;color:var(--gray-mid)">{$_('agents_extra.available_to_add')}</div>
                    {#each availableSkills as s}
                        <div style="display:flex;align-items:center;gap:0.5rem;padding:0.3rem 0;font-size:0.8rem">
                            <span style="font-family:var(--font-grotesk);font-weight:600">{s.name}</span>
                            <span class="badge" style="background:var(--tone-neutral-bg);color:var(--tone-neutral-text);font-size:0.6rem;padding:0.1rem 0.3rem;border-radius:3px">{s.category}</span>
                            <span style="flex:1;color:var(--gray-mid);font-size:0.75rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{s.description}</span>
                            <button class="btn btn-sm btn-primary" on:click={() => assignSkill(s.name)}>{$_('agents_extra.add_skill_btn')}</button>
                        </div>
                    {/each}
                </div>
            {/if}

            <!-- MCP Servers -->
            <div style="padding:1rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg);margin-top:0.5rem;display:flex;justify-content:space-between;align-items:center">
                <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700;text-transform:uppercase">{$_('agents.mcp_servers')}</span>
                <button class="btn btn-sm btn-primary" on:click={openMcpModal}>+ {$_('common.add')}</button>
            </div>
            <div>
                {#if mcpServers.length === 0}
                    <div class="empty">{$_('agents.no_mcp_servers')}</div>
                {:else}
                    {#each mcpServers as srv}
                        {@const sourceStyle = srv.source === 'core' ? 'background:var(--accent);color:var(--accent-contrast)' : srv.source === 'skill' ? 'background:var(--tone-lilac-bg);color:var(--tone-lilac-text)' : srv.source === 'custom' ? 'background:var(--tone-info-bg);color:var(--tone-info-text)' : 'background:var(--surface-3)'}
                        <div class="token-item" style={srv.source === 'custom' && !srv.enabled ? 'opacity:0.5' : ''}>
                            <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700">{srv.name}</span>
                            <span class="badge" style="{sourceStyle};font-size:0.6rem">{srv.source}</span>
                            <span class="badge badge-model" style="font-size:0.6rem">{srv.server_type || 'stdio'}</span>
                            {#if srv.source === 'custom'}
                                <StatusBadge status={srv.enabled ? 'on' : 'off'} label={srv.enabled ? $_('common.enabled') : $_('common.disabled')} />
                            {/if}
                            <span style="flex:1"></span>
                            {#if srv.source === 'custom'}
                                <button class="btn btn-sm" on:click={() => toggleMcpServer(srv.name, !srv.enabled)}>{srv.enabled ? $_('common.disable') : $_('common.enable')}</button>
                                <button class="btn btn-sm btn-danger" on:click={() => removeMcpServer(srv.name)}>X</button>
                            {/if}
                        </div>
                    {/each}
                {/if}
            </div>

            {/if}<!-- end tools tab -->

            {#if activeTab === 'scheduling'}
            <!-- Triggers -->
            <div style="padding:1rem 1.5rem;background:var(--surface-2);border-radius:var(--radius-lg);margin-top:0.5rem;display:flex;justify-content:space-between;align-items:center">
                <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700;text-transform:uppercase">{$_('agents.triggers')}</span>
                <button class="btn btn-sm btn-primary" on:click={openTriggerModal}>+ {$_('common.add')}</button>
            </div>
            <div>
                {#if triggers.length === 0}
                    <div class="empty">{$_('agents.no_triggers')}</div>
                {:else}
                    {#each triggers as t}
                        <div class="token-item" style="flex-wrap:wrap;gap:0.4rem">
                            <span class="badge badge-{t.trigger_type === 'webhook' ? 'model' : t.trigger_type === 'url' ? 'running' : 'off'}">{t.trigger_type}</span>
                            <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:600;flex:1;min-width:100px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{t.name || t.trigger_type}</span>
                            <StatusBadge status={t.enabled ? 'on' : 'off'} label={t.enabled ? $_('common.on') : $_('common.off')} />
                            {#if t.fire_count > 0}
                                <span style="font-family:var(--font-body);font-size:0.7rem;color:var(--text-muted)">{t.fire_count}× fired</span>
                            {/if}
                            {#if t.last_fired_at}
                                <span style="font-family:var(--font-body);font-size:0.7rem;color:var(--text-muted)">{timeAgo(t.last_fired_at)}</span>
                            {/if}
                            <button class="btn btn-sm" on:click={() => toggleTrigger(t.id, !t.enabled)}>{t.enabled ? $_('common.disable') : $_('common.enable')}</button>
                            {#if t.trigger_type === 'webhook'}<button class="btn btn-sm" on:click={() => rotateTriggerToken(t.id)} title="Rotate webhook token"><span class="material-symbols-outlined" style="font-size:0.9rem">key</span></button>{/if}
                            <button class="btn btn-sm" on:click={() => testTrigger(t.id)}>{$_('common.test')}</button>
                            <button class="btn btn-sm btn-danger" on:click={() => deleteTrigger(t.id)}>X</button>
                        </div>
                    {/each}
                {/if}
            </div>

            <!-- Schedules / Cron Jobs -->
            <SectionHeader title={$_('agents.cron_jobs')} variant="detail" style="margin-top:0.5rem">
                <button slot="actions" class="btn btn-sm btn-primary" on:click={() => cronModalOpen = true}>+ {$_('agents.cron_job')}</button>
            </SectionHeader>
            <div>
                {#if schedules.length === 0}
                    <div class="empty" style="padding:0.8rem 1.5rem;font-size:0.8rem">{$_('agents.no_schedules')}</div>
                {:else}
                    {#each schedules as s}
                        <div class="token-item" style="flex-wrap:wrap;gap:0.4rem;{!s.enabled ? 'opacity:0.5' : ''}">
                            <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700">{s.name || 'unnamed'}</span>
                            <span style="font-family:var(--font-grotesk);font-size:0.75rem;color:var(--gray-mid)">{s.cron}</span>
                            {#if s.one_shot}<span class="badge" style="background:var(--tone-warning-bg,#FEF3C7);color:var(--tone-warning-text,#92400e);font-size:0.65rem">once</span>{/if}
                            <span class="badge badge-{s.enabled ? 'on' : 'off'}">{s.enabled ? $_('common.active') : $_('common.off')}</span>
                            <span style="flex:1"></span>
                            <button class="btn btn-sm" on:click={() => toggleSchedule(s.id, !s.enabled)}>{s.enabled ? $_('common.disable') : $_('common.enable')}</button>
                            <button class="btn btn-sm btn-danger" on:click={() => removeSchedule(s.id)}>X</button>
                        </div>
                    {/each}
                {/if}
            </div>
            {/if}<!-- end scheduling tab -->

            {#if activeTab === 'runtime'}
            {@const currentAgentData = agentList.find(a => a.name === currentAgent) || {}}
            {@const detailTransport = (currentAgentData.transport || 'sdk').toLowerCase()}
            {@const detailRuntime = currentAgentData.runtime || 'claude_sdk'}
            {@const detailTransportDisabled = detailRuntime !== 'claude_sdk'}
            {@const detailContainerStatus = containerStatusFor(currentAgent) || {}}
            {@const detailContainerBusy = containerOperationInFlight(currentAgent)}
            {@const detailIsContainer = (currentAgentData.isolation_mode || detailIsolationMode || 'local').toLowerCase() === 'container'}
            <!-- Transport -->
            <SectionHeader title="Transport" variant="detail" />
            <div class="token-item">
                <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700">{detailTransport.toUpperCase()}</span>
                <StatusBadge status={detailTransport === 'tmux' ? 'on' : 'off'} label={detailTransport === 'tmux' ? 'Claude CLI in tmux' : 'In-process Agent SDK'} />
                <span style="flex:1"></span>
                <span style="font-size:0.7rem;color:var(--gray-mid)">stop &amp; restart agent to apply</span>
                <button class="btn btn-sm"
                        style={detailTransportDisabled ? 'opacity:0.4;cursor:not-allowed' : ''}
                        disabled={detailTransportDisabled}
                        title={detailTransportDisabled ? 'Tmux transport requires claude_sdk runtime' : 'Switch transport'}
                        on:click={() => toggleAgentTransport(currentAgent, detailTransport, detailRuntime)}>
                    → {detailTransport === 'tmux' ? 'SDK' : 'TMUX'}
                </button>
            </div>

            <!-- Isolation -->
            <SectionHeader title="Isolation" variant="detail" style="margin-top:0.5rem" />
            <div class="containerize-panel">
                <div class="containerize-head">
                    <div>
                        <div class="containerize-title">{detailIsContainer ? 'Containerized' : 'Local execution'}</div>
                        <div class="containerize-sub">
                            {#if detailIsContainer}
                                {currentAgentData.container_image || detailContainerImage || detailContainerStatus.image || 'container image not reported'}
                            {:else}
                                Runs on the daemon host.
                            {/if}
                        </div>
                    </div>
                    <span class="badge" style={containerStatusStyle(currentAgentData)}>{containerStatusLabel(currentAgentData)}</span>
                </div>

                {#if detailContainerStatus.message}
                    <div class="containerize-message {detailContainerStatus.status === 'error' ? 'error' : ''}">
                        {detailContainerStatus.message}
                    </div>
                {/if}

                <div class="containerize-runtime">
                    <span>{containerRuntimeMessage()}</span>
                    <button class="btn btn-sm" disabled={containerRuntimeLoading} on:click={loadContainerRuntime}>
                        {containerRuntimeLoading ? 'Checking...' : 'Recheck'}
                    </button>
                </div>

                {#if !detailIsContainer}
                    <div class="containerize-actions">
                        <button class="btn btn-primary"
                                disabled={containerizeDisabled(currentAgentData)}
                                title={containerizeDisabledReason(currentAgentData)}
                                on:click={() => containerizeAgent(currentAgent)}>
                            {#if detailContainerBusy}Working...{:else}<span class="material-symbols-outlined" aria-hidden="true" style="font-size:1rem;vertical-align:-3px;margin-right:0.25rem">deployed_code</span>Containerize{/if}
                        </button>
                        <button class="btn btn-sm" on:click={() => containerAdvancedOpen = !containerAdvancedOpen}>
                            {containerAdvancedOpen ? 'Hide image' : 'Image override'}
                        </button>
                    </div>
                    {#if containerAdvancedOpen}
                        <input type="text" class="form-input containerize-image"
                               bind:value={containerImageOverride}
                               placeholder={containerRuntime.default_image || 'registry/image:tag'}
                               autocomplete="off" spellcheck="false">
                    {/if}
                    {#if !containerRuntime.default_image && !containerImageOverride.trim()}
                        <div class="containerize-message">No default image is configured. Enter an override image to enable one-click containerization.</div>
                    {/if}
                {:else}
                    <div class="containerize-actions">
                        <button class="btn btn-sm btn-danger"
                                disabled={detailContainerBusy}
                                on:click={() => decontainerizeAgent(currentAgent)}>
                            {detailContainerBusy ? 'Working...' : 'Return to local'}
                        </button>
                    </div>
                {/if}
            </div>

            <!-- Live Sessions (formerly Streaming Sessions) -->
            <SectionHeader title={$_('agents.live_sessions')} variant="detail" style="margin-top:0.5rem">
                <button slot="actions" class="btn btn-sm btn-primary" on:click={createStreamingSession}>+ {$_('agents.session')}</button>
            </SectionHeader>
            <div>
                {#if streamingSessions.length === 0}
                    <div class="empty">{$_('agents.no_live_sessions')}</div>
                {:else}
                    {#each streamingSessions as ss}
                        <div class="token-item">
                            <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700">{ss.label}</span>
                            <StatusBadge status={ss.connected ? 'on' : 'off'} label={ss.connected ? $_('agents.connected') : $_('agents.disconnected')} />
                            {#if ss.stats?.pending_responses > 0}<span class="badge" style="background:#fef3c7;color:#92400e">{ss.stats.pending_responses} pending</span>{/if}
                            <span style="flex:1"></span>
                            {#if ss.label !== 'main'}<button class="btn btn-sm btn-danger" on:click={() => deleteStreamingSession(ss.label)}>X</button>{/if}
                        </div>
                    {/each}
                {/if}
            </div>

            <!-- Conversations (formerly Active Sessions) -->
            <SectionHeader title={$_('agents.conversations')} variant="detail" style="margin-top:0.5rem" />
            <div>
                {#if agentSessions.length === 0}
                    <div class="empty">{$_('agents.no_conversations')}</div>
                {:else}
                    {#each agentSessions as s}
                        {@const sType = s.session_type || 'chat'}
                        {@const typeStyle = sType === 'main' ? 'background:var(--accent);color:var(--accent-contrast)' : sType === 'worker' ? 'background:var(--tone-neutral-bg);color:var(--tone-neutral-text)' : 'background:var(--tone-info-bg);color:var(--tone-info-text)'}
                        <div class="token-item">
                            <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700">{s.id}</span>
                            <span class="badge" style={typeStyle}>{sType}</span>
                            <span class="badge badge-{s.state === 'idle' ? 'on' : s.state === 'running' ? 'model' : 'off'}">{s.state}</span>
                            <span style="font-family:var(--font-grotesk);font-size:0.75rem;color:var(--gray-mid)">{s.context_used_pct}% ctx</span>
                            <span style="flex:1"></span>
                            <button class="btn btn-sm" on:click={() => window.location.hash = `/chat#${s.id}`}>{$_('agents_extra.session_chat_btn')}</button>
                        </div>
                    {/each}
                {/if}
            </div>
            {/if}<!-- end runtime tab -->
    </Modal>
</div>

<!-- Wizard -->
{#if wizardOpen}
    <div class="wizard-overlay">
        <div class="wizard">
            <div class="wizard-header">
                <div class="wizard-title">{importMode ? $_('agents.wiz_import_title') : $_('agents.wiz_new_title')}<span class="y">.</span></div>
                <div class="wizard-sub">{importMode ? $_('agents.wiz_import_sub') : $_('agents.wiz_new_sub')}</div>
            </div>

            {#if !importMode && wizStep === -1}
                <!-- Entry choice screen -->
                <div class="wizard-body">
                    <div class="wizard-label">{$_('agents.wiz_how_start')}</div>
                    <div class="wizard-hint">{$_('agents.wiz_choose_path')}</div>
                    <div class="import-entry-grid">
                        <div class="import-entry-card" role="button" tabindex="0" on:click={() => { wizStep = 0; }} on:keydown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); wizStep = 0; } }}>
                            <div class="import-entry-title">{$_('agents.wiz_scratch_title')}</div>
                            <div class="import-entry-desc">{$_('agents.wiz_scratch_desc')}</div>
                        </div>
                        <div class="import-entry-card import-entry-disabled">
                            <div class="import-entry-title">{$_('agents.wiz_template_title')}</div>
                            <div class="import-entry-desc">{$_('agents.wiz_template_desc')}</div>
                        </div>
                        <div class="import-entry-card" role="button" tabindex="0" on:click={() => { importMode = true; importStep = 1; }} on:keydown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); importMode = true; importStep = 1; } }}>
                            <div class="import-entry-title">{$_('agents.wiz_import_openclaw_title')}</div>
                            <div class="import-entry-desc">{$_('agents.wiz_import_openclaw_desc')}</div>
                        </div>
                    </div>
                </div>
                <div class="wizard-footer">
                    <span></span>
                    <button class="wizard-btn" on:click={closeWizard} style="color:var(--gray-mid)">{$_('common.cancel')}</button>
                    <span></span>
                </div>

            {:else if importMode}
                <!-- Import flow -->
                <div class="wizard-progress">
                    {#each [0, 1, 2] as i}
                        <div class="wizard-step-dot" class:active={i === importStep - 1} class:done={i < importStep - 1}></div>
                    {/each}
                </div>
                {#if importStep === 1}
                    <!-- Upload step -->
                    <div class="wizard-body">
                        <div class="wizard-label">{$_('agents.import_workspace_label')}</div>
                        <div class="wizard-hint">{$_('agents.import_workspace_hint')}</div>

                        <!-- Directory path input -->
                        <div class="wizard-label" style="margin-top:0.75rem;font-size:0.65rem">{$_('agents.import_dir_label')}</div>
                        <div class="import-file-row">
                            <input type="text" class="wizard-input" style="margin:0;flex:1;font-size:0.8rem" bind:value={importDirPath} placeholder="/Users/you/.openclaw/agents/alice">
                        </div>

                        <!-- Divider -->
                        <div style="display:flex;align-items:center;gap:0.5rem;margin:0.75rem 0;color:var(--gray-mid);font-size:0.7rem">
                            <div style="flex:1;height:1px;background:var(--surface-dim)"></div>
                            <span>{$_('agents.import_or_upload')}</span>
                            <div style="flex:1;height:1px;background:var(--surface-dim)"></div>
                        </div>

                        <!-- Drop zone -->
                        <div
                            class="import-dropzone"
                            class:dragover={importDragover}
                            on:dragover|preventDefault={() => importDragover = true}
                            on:dragleave={() => importDragover = false}
                            on:drop|preventDefault={(e) => { importDragover = false; importDirPath = ''; const f = e.dataTransfer?.files?.[0]; if (f) importFiles = { ...importFiles, workspace: f }; }}
                            on:click={() => { const i = document.createElement('input'); i.type='file'; i.accept='.zip'; i.onchange = (/** @type {any} */ e) => { if (e.target?.files?.[0]) { importDirPath = ''; importFiles = { ...importFiles, workspace: e.target.files[0] }; } }; i.click(); }}
                        >
                            {#if importFiles.workspace}
                                <div class="import-dropzone-file">{importFiles.workspace.name}</div>
                                <div class="import-dropzone-hint">{$_('agents.import_click_change')}</div>
                            {:else}
                                <div class="import-dropzone-label">{$_('agents.import_drop_label')}</div>
                                <div class="import-dropzone-hint">{$_('agents.import_drop_hint')}</div>
                            {/if}
                        </div>

                        <div class="wizard-label" style="margin-top:1rem">{$_('agents.import_config_label')} <span style="color:var(--gray-mid);font-weight:400;text-transform:none">({$_('agents.import_config_optional')})</span></div>
                        <div class="wizard-hint" style="margin-top:-0.5rem">{$_('agents.import_config_hint')}</div>
                        <div class="import-file-row">
                            <span class="import-file-name">{importFiles.config ? importFiles.config.name : $_('agents.import_no_file')}</span>
                            <button class="wizard-btn" style="padding:0.4rem 0.8rem;font-size:0.7rem" on:click={() => { const i = document.createElement('input'); i.type='file'; i.accept='.json'; i.onchange=(/** @type {any} */ e)=>{if(e.target?.files?.[0]) importFiles={...importFiles,config:e.target.files[0]}}; i.click(); }}>{$_('agents.import_browse')}</button>
                        </div>

                        <div class="wizard-label" style="margin-top:0.75rem">{$_('agents.import_lock_label')} <span style="color:var(--gray-mid);font-weight:400;text-transform:none">({$_('agents.import_config_optional')})</span></div>
                        <div class="wizard-hint" style="margin-top:-0.5rem">{$_('agents.import_lock_hint')}</div>
                        <div class="import-file-row">
                            <span class="import-file-name">{importFiles.lock ? importFiles.lock.name : $_('agents.import_no_file')}</span>
                            <button class="wizard-btn" style="padding:0.4rem 0.8rem;font-size:0.7rem" on:click={() => { const i = document.createElement('input'); i.type='file'; i.accept='.json'; i.onchange=(/** @type {any} */ e)=>{if(e.target?.files?.[0]) importFiles={...importFiles,lock:e.target.files[0]}}; i.click(); }}>{$_('agents.import_browse')}</button>
                        </div>

                        {#if importError}
                            <div class="import-error">{importError}</div>
                        {/if}
                    </div>
                    <div class="wizard-footer">
                        <button class="wizard-btn" on:click={() => { importMode = false; wizStep = -1; }}>{$_('common.back')}</button>
                        <button class="wizard-btn" on:click={closeWizard} style="color:var(--gray-mid)">{$_('common.cancel')}</button>
                        <button class="wizard-btn wizard-btn-primary" on:click={importParse} disabled={importLoading || (!importFiles.workspace && !importDirPath)}>
                            {importLoading ? $_('agents.import_parsing') : $_('agents.import_parse')}
                        </button>
                    </div>

                {:else if importStep === 2}
                    <!-- Preview step -->
                    <div class="wizard-body">
                        {#if importLoading}
                            <div class="import-loading">
                                <div class="import-spinner"></div>
                                <div class="import-loading-text">{$_('agents.import_analyzing')}</div>
                            </div>
                        {:else if importPreview}
                            {@const p = importPreview}

                            <!-- Identity section -->
                            <div class="import-section">
                                <div class="import-section-header">
                                    <span class="wizard-label" style="margin:0">{$_('agents.import_identity_section')}</span>
                                    <span class="import-badge" style={importStatusBadgeStyle(p.identity?.status || 'ok')}><span class="material-symbols-outlined" style="font-size:0.9rem">{importStatusIcon(p.identity?.status || 'ok')}</span></span>
                                </div>
                                <div class="import-field-row">
                                    <span class="import-field-key">{$_('agents.import_name_field')}</span>
                                    <span class="import-field-val">{p.identity?.name || '—'}</span>
                                </div>
                                {#if p.identity?.soul_preview}
                                    <div class="import-field-row">
                                        <span class="import-field-key">{$_('agents.import_soul_field')}</span>
                                        <span class="import-field-val import-truncate">{p.identity.soul_preview}</span>
                                    </div>
                                {/if}
                                {#if p.identity?.boundaries_preview}
                                    <div class="import-field-row">
                                        <span class="import-field-key">{$_('agents.import_boundaries_field')}</span>
                                        <span class="import-field-val import-truncate">{p.identity.boundaries_preview}</span>
                                    </div>
                                {/if}
                            </div>

                            <!-- Memory section -->
                            <div class="import-section">
                                <div class="import-section-header">
                                    <span class="wizard-label" style="margin:0">{$_('agents.import_memory_section')}</span>
                                    <span class="import-count-badge">{$_('agents.import_memories_count', { values: { count: p.memory?.count ?? 0 } })}</span>
                                </div>
                                {#if p.memory_store_available === false && (p.memory?.count ?? 0) > 0}
                                    <div style="background:rgba(239,68,68,0.12);border-radius:var(--radius-lg);padding:0.5rem 0.75rem;font-size:0.75rem;color:var(--red,#ef4444);margin-bottom:0.4rem">
                                        <span class="material-symbols-outlined" style="font-size:0.9rem;vertical-align:middle">warning</span> {$_('agents.import_memory_unavailable', { values: { count: p.memory.count } })}
                                    </div>
                                {/if}
                                {#if p.memory?.samples && p.memory.samples.length > 0}
                                    {#each p.memory.samples.slice(0,3) as sample}
                                        <div class="import-memory-sample">{sample}</div>
                                    {/each}
                                {:else}
                                    <div class="import-empty">{$_('agents.import_no_memory')}</div>
                                {/if}
                            </div>

                            <!-- Connections section -->
                            <div class="import-section">
                                <div class="import-section-header">
                                    <span class="wizard-label" style="margin:0">{$_('agents.import_connections_section')}</span>
                                </div>
                                {#if p.connections && p.connections.length > 0}
                                    {#each p.connections as conn}
                                        <div class="import-conn-row">
                                            <span class="import-field-key">{conn.platform}</span>
                                            <span class="import-badge" style={importStatusBadgeStyle(conn.status)} title={conn.note || ''}>
                                                <span class="material-symbols-outlined" style="font-size:0.9rem">{importStatusIcon(conn.status)}</span> {conn.note ? conn.note : ''}
                                            </span>
                                        </div>
                                    {/each}
                                {:else}
                                    <div class="import-empty">{$_('agents.import_no_connections')}</div>
                                {/if}
                            </div>

                            <!-- Automation section -->
                            <div class="import-section">
                                <div class="import-section-header">
                                    <span class="wizard-label" style="margin:0">{$_('agents.import_automation_section')}</span>
                                </div>
                                {#if p.skills && p.skills.length > 0}
                                    {#each p.skills as skill}
                                        <div class="import-conn-row">
                                            <span class="import-field-key">{skill.name}</span>
                                            <span class="import-badge" style={importStatusBadgeStyle(skill.status)} title={skill.note || ''}>
                                                <span class="material-symbols-outlined" style="font-size:0.9rem">{importStatusIcon(skill.status)}</span>
                                            </span>
                                        </div>
                                    {/each}
                                {/if}
                                {#if (p.schedules_count ?? 0) > 0}
                                    <div class="import-field-row">
                                        <span class="import-field-key">{$_('agents.import_schedules_field')}</span>
                                        <span class="import-field-val">{$_('agents.import_schedules_count', { values: { count: p.schedules_count, plural: p.schedules_count !== 1 ? 's' : '' } })}</span>
                                    </div>
                                {/if}
                                {#if (!p.skills || p.skills.length === 0) && (p.schedules_count ?? 0) === 0}
                                    <div class="import-empty">{$_('agents.import_none_detected')}</div>
                                {/if}
                            </div>

                            <!-- Warnings summary -->
                            {#if p.warnings && p.warnings.length > 0}
                                <div class="import-warnings">
                                    <div class="import-warnings-title"><span class="material-symbols-outlined" style="font-size:0.9rem;vertical-align:middle">warning</span> {$_('agents.import_warnings_title', { values: { count: p.warnings.length, plural: p.warnings.length !== 1 ? 's' : '', singular_s: p.warnings.length === 1 ? 's' : '' } })}</div>
                                    {#each p.warnings as w}
                                        <div class="import-warning-item">— {w}</div>
                                    {/each}
                                </div>
                            {/if}

                            {#if importError}
                                <div class="import-error">{importError}</div>
                            {/if}
                        {/if}
                    </div>
                    <div class="wizard-footer">
                        <button class="wizard-btn" on:click={() => { importStep = 1; importPreview = null; importError = null; }}>{$_('common.back')}</button>
                        <button class="wizard-btn" on:click={closeWizard} style="color:var(--gray-mid)">{$_('common.cancel')}</button>
                        <button class="wizard-btn wizard-btn-primary" on:click={importApply} disabled={importLoading || !importPreview}>
                            {importLoading ? $_('agents.import_working') : $_('agents.import_confirm')}
                        </button>
                    </div>

                {:else if importStep === 3}
                    <!-- Confirm / progress step -->
                    <div class="wizard-body">
                        {#if importLoading}
                            <div class="import-loading">
                                <div class="import-spinner"></div>
                                <div class="import-loading-text">{$_('agents.import_creating_agent')}</div>
                            </div>
                        {:else if importProgress.done}
                            <div class="import-done">
                                <div class="import-done-icon"><span class="material-symbols-outlined" style="font-size:2.5rem">celebration</span></div>
                                <div class="import-done-title">{$_('agents.import_agent_ready', { values: { name: importAgentName } })}</div>
                                {#if importAgentName && importAgentName.endsWith('-imported')}
                                    <div class="import-done-note">{@html $_('agents.import_agent_renamed_note', { values: { name: importAgentName } })}</div>
                                {/if}
                                {#if importProgress.failed > 0}
                                    <div class="import-done-warn"><span class="material-symbols-outlined" style="font-size:0.9rem;vertical-align:middle">warning</span> {$_('agents.import_memories_partial', { values: { imported: importProgress.imported, failed: importProgress.failed } })}</div>
                                {:else}
                                    <div class="import-done-stat">{$_('agents.import_memories_success', { values: { count: importProgress.imported } })}</div>
                                {/if}
                                <div class="import-done-actions">
                                    <button class="wizard-btn wizard-btn-primary" on:click={() => { closeWizard(); window.location.hash = `/agents/${importAgentName}`; }}>{$_('agents.import_configure_btn')}</button>
                                    <button class="wizard-btn" on:click={() => { closeWizard(); window.location.hash = `/chat`; }}>{$_('agents.import_chat_btn')}</button>
                                </div>
                            </div>
                        {:else}
                            <!-- Memory import in progress -->
                            {#if true}
                                {@const pct = importProgress.total > 0 ? Math.round((importProgress.imported + importProgress.failed) / importProgress.total * 100) : 0}
                                <div class="import-progress-wrap">
                                    <div class="import-done-icon"><span class="material-symbols-outlined" style="font-size:2.5rem">settings</span></div>
                                    <div class="import-loading-text">{$_('agents.import_importing_memories')}</div>
                                    <div class="import-progress-bar-bg">
                                        <div class="import-progress-bar-fill" style="width:{pct}%"></div>
                                    </div>
                                    <div class="import-progress-label">{importProgress.imported + importProgress.failed} / {importProgress.total} ({pct}%)</div>
                                </div>
                            {/if}
                        {/if}
                        {#if importError}
                            <div class="import-error">{importError}</div>
                        {/if}
                    </div>
                    {#if !importProgress.done && !importLoading}
                        <div class="wizard-footer">
                            <span></span>
                            <button class="wizard-btn" on:click={closeWizard} style="color:var(--gray-mid)">{$_('agents.import_close_bg')}</button>
                            <span></span>
                        </div>
                    {:else if importProgress.done}
                        <div class="wizard-footer">
                            <span></span>
                            <button class="wizard-btn" on:click={closeWizard} style="color:var(--gray-mid)">{$_('common.close')}</button>
                            <span></span>
                        </div>
                    {/if}
                {/if}

            {:else}
                <!-- Standard wizard steps -->
                <div class="wizard-progress">
                    {#each Array(wizTotalSteps) as _, i}
                        <div class="wizard-step-dot" class:active={i === wizStep} class:done={i < wizStep}></div>
                    {/each}
                </div>
                <div class="wizard-body">
                    {#if wizStep === 0}
                        <div class="wizard-label">Name</div>
                        <div class="wizard-hint">What your agent goes by.</div>
                        <input type="text" class="wizard-input" bind:value={wizDisplayName} on:input={() => { wizName = wizDisplayName.toLowerCase().replace(/\s+/g, '-').replace(/[^a-z0-9_-]/g, ''); }} placeholder={$_('agents_extra.wiz_name_placeholder')}>
                        {#if wizDisplayName}<div class="wizard-id-preview">ID: {wizName}</div>{/if}
                        <div class="wizard-label" style="margin-top:0.5rem">Pronouns <span style="color:var(--gray-mid);font-weight:400;text-transform:none">(optional)</span></div>
                        <input type="text" class="wizard-input" bind:value={wizPronouns} placeholder="e.g. he/him, she/her, they/them">
                    {:else if wizStep === 1}
                        <div class="wizard-label">Brain</div>
                        <div class="wizard-hint">Pick the thinking engine.</div>

                        <!-- Provider dropdown -->
                        <div style="margin-bottom:1rem">
                            <select class="wizard-input" style="margin:0" value={wizProviderRef || (wizProviderUrl === 'codex_cli' ? '__codex__' : wizCustomProvider ? '__custom__' : '__anthropic__')}
                                on:change={(e) => {
                                    const v = e.target.value;
                                    if (v === '__anthropic__') { wizProviderRef = ''; wizCustomProvider = false; wizProviderUrl = ''; wizProviderKey = ''; wizProviderModel = ''; if (!wizModel) wizModel = 'claude-opus-4-6'; }
                                    else if (v === '__codex__') { wizProviderRef = ''; wizCustomProvider = false; wizProviderUrl = 'codex_cli'; wizProviderKey = ''; wizProviderModel = 'o3'; wizModel = ''; }
                                    else if (v === '__custom__') { wizCustomProvider = true; wizProviderRef = ''; wizModel = ''; wizProviderUrl = ''; }
                                    else { wizProviderRef = v; wizCustomProvider = false; wizModel = ''; wizProviderUrl = ''; wizProviderKey = ''; }
                                }}>
                                <option value="__anthropic__">{$_('settings.default_provider_none')}</option>
                                <option value="__codex__">Codex CLI (OpenAI)</option>
                                {#each globalProviders as gp}
                                    <option value={gp.id}>{gp.name}{gp.provider_model ? ' · ' + gp.provider_model : ''}</option>
                                {/each}
                                <option value="__custom__">{$_('agents_extra.provider_preset_custom')}</option>
                            </select>
                        </div>

                        <!-- Model tier buttons (for Anthropic default) -->
                        {#if !wizProviderRef && !wizCustomProvider && wizProviderUrl !== 'codex_cli'}
                            <div class="wizard-options">
                                {#each (anthropicModels.length ? anthropicModels : [{model_id:'claude-opus-4-6',display_name:'OPUS',description:'Maximum intelligence.'},{model_id:'claude-sonnet-4-6',display_name:'SONNET',description:'Fast + smart. Daily driver.'},{model_id:'claude-haiku-4-5',display_name:'HAIKU',description:'Lightning fast. Simple tasks.'}]) as m}
                                    <div class="wizard-option" class:selected={wizModel === m.model_id}
                                         role="button" tabindex="0" aria-pressed={wizModel === m.model_id}
                                         on:click={() => { wizModel = m.model_id; }}
                                         on:keydown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); wizModel = m.model_id; } }}>
                                        <div class="wizard-option-title">{m.display_name}</div>
                                        <div class="wizard-option-desc">{m.description}</div>
                                    </div>
                                {/each}
                            </div>
                        {/if}

                        <!-- Model tier buttons (for Codex CLI) -->
                        {#if wizProviderUrl === 'codex_cli'}
                            <div class="wizard-options">
                                {#each (openaiModels.length ? openaiModels : [{model_id:'gpt-5.4',display_name:'GPT-5.4',description:'Flagship. Complex reasoning & coding.'},{model_id:'gpt-5.4-mini',display_name:'GPT-5.4 MINI',description:'Fast + capable. Daily driver.'},{model_id:'gpt-5.4-nano',display_name:'GPT-5.4 NANO',description:'Cheapest. High-volume tasks.'}]) as m}
                                    <div class="wizard-option" class:selected={wizProviderModel === m.model_id}
                                         role="button" tabindex="0" aria-pressed={wizProviderModel === m.model_id}
                                         on:click={() => { wizProviderModel = m.model_id; }}
                                         on:keydown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); wizProviderModel = m.model_id; } }}>
                                        <div class="wizard-option-title">{m.display_name}</div>
                                        <div class="wizard-option-desc">{m.description}</div>
                                    </div>
                                {/each}
                            </div>
                            <input type="text" class="wizard-input" bind:value={wizProviderModel}
                                placeholder="Or enter a model string (e.g. o3, gpt-4.1)"
                                style="margin-top:0.5rem">
                        {/if}

                        <!-- Model string for global provider -->
                        {#if wizProviderRef}
                            <input type="text" class="wizard-input" bind:value={wizProviderModel}
                                placeholder="Model string (e.g. glm-5.1, gpt-4o)"
                                style="margin-top:0.5rem">
                        {/if}

                        <!-- Custom provider fields -->
                        {#if wizCustomProvider}
                            <div style="display:flex;flex-direction:column;gap:0.5rem">
                                <input type="text" class="wizard-input" bind:value={wizProviderUrl}
                                    placeholder="Provider URL (e.g. https://api.z.ai/api/anthropic)" style="margin:0">
                                <input type="password" class="wizard-input" bind:value={wizProviderKey}
                                    placeholder="API key" style="margin:0">
                                <input type="text" class="wizard-input" bind:value={wizProviderModel}
                                    placeholder="Model string (e.g. glm-5.1, gpt-4o)" style="margin:0">
                            </div>
                        {/if}

                        <!-- Thinking Effort -->
                        <div class="wizard-label" style="margin-top:1rem">{$_('agents_extra.effort_label')}</div>
                        <div class="wizard-hint">How hard the model thinks before responding.</div>
                        <div class="wizard-options" style="grid-template-columns:repeat(4,1fr)">
                            {#each [['low','LOW','Fast, simple.'],['medium','MEDIUM','Balanced.'],['high','HIGH','Thorough.'],['max','MAX','Deep reasoning.']] as [val, title, desc]}
                                <div class="wizard-option" class:selected={wizThinkingEffort === val}
                                     role="button" tabindex="0" aria-pressed={wizThinkingEffort === val}
                                     on:click={() => { wizThinkingEffort = val; }}
                                     on:keydown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); wizThinkingEffort = val; } }}>
                                    <div class="wizard-option-title">{title}</div>
                                    <div class="wizard-option-desc">{desc}</div>
                                </div>
                            {/each}
                        </div>
                    {:else if wizStep === 2}
                        <div class="wizard-label">Heart Config</div>
                        <div class="wizard-hearts">
                            {#each [['sidekick','ᓚᘏᗢ','Sidekick','Personal assistant.'],['worker','>_','Worker','Heads-down coder.'],['lead','[*]','Team Lead','Reviews code, coordinates.'],['custom','{?}','Custom','Write your own.']] as [val, icon, title, desc]}
                                <div class="wizard-heart" class:selected={wizHeart === val} role="button" tabindex="0" aria-pressed={wizHeart === val} on:click={() => { wizHeart = val; wizRole = val === 'custom' ? 'sidekick' : val; wizAutoStart = (val === 'sidekick' || val === 'lead'); }} on:keydown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); wizHeart = val; wizRole = val === 'custom' ? 'sidekick' : val; wizAutoStart = (val === 'sidekick' || val === 'lead'); } }}>
                                    <div class="wizard-heart-icon">{icon}</div>
                                    <div class="wizard-heart-name">{title}</div>
                                    <div class="wizard-heart-desc">{desc}</div>
                                </div>
                            {/each}
                        </div>
                        {#if wizHeart === 'custom'}
                            <textarea class="wizard-input" bind:value={wizCustomSoul} rows="5" placeholder="Write your agent's soul..."></textarea>
                        {/if}
                        <!-- Advanced Settings -->
                        <div style="margin-top:1.2rem">
                            <button class="btn btn-sm" style="color:var(--gray-mid);font-size:0.75rem" on:click={() => wizShowAdvanced = !wizShowAdvanced}>
                                {wizShowAdvanced ? '▾' : '▸'} {$_('agents_extra.advanced_settings')}
                            </button>
                            {#if wizShowAdvanced}
                            <div style="margin-top:0.5rem;padding:1rem;background:var(--surface-1);border-radius:var(--radius-lg);display:flex;flex-direction:column;gap:0.8rem">
                                <div style="display:flex;gap:1rem;flex-wrap:wrap">
                                    <div style="flex:1;min-width:120px">
                                        <div style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid);text-transform:uppercase;margin-bottom:0.3rem">{$_('agents_extra.advanced_max_turns')}</div>
                                        <input type="number" class="wizard-input" style="margin:0" bind:value={wizMaxTurns} min="0" placeholder="0 = unlimited">
                                    </div>
                                    <div style="flex:1;min-width:120px">
                                        <div style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid);text-transform:uppercase;margin-bottom:0.3rem">{$_('agents_extra.advanced_timeout')}</div>
                                        <input type="number" class="wizard-input" style="margin:0" bind:value={wizTimeout} min="30" placeholder="300">
                                    </div>
                                    <div style="flex:1;min-width:120px">
                                        <div style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid);text-transform:uppercase;margin-bottom:0.3rem">{$_('agents_extra.advanced_max_sessions')}</div>
                                        <input type="number" class="wizard-input" style="margin:0" bind:value={wizMaxSessions} min="1" max="20" placeholder="5">
                                    </div>
                                </div>
                                <label style="display:flex;align-items:center;gap:0.5rem;font-family:var(--font-grotesk);font-size:0.78rem;cursor:pointer">
                                    <input type="checkbox" bind:checked={wizPlainTextFallback}> {$_('agents_extra.advanced_plain_text')}
                                </label>
                                <div>
                                    <div style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid);text-transform:uppercase;margin-bottom:0.3rem">Transport</div>
                                    <div style="display:flex;gap:0.5rem">
                                        <button type="button" class="wizard-option" class:selected={wizTransport === 'tmux'}
                                                style="flex:1;text-align:left;padding:0.5rem 0.7rem;{!wizIsAnthropic ? 'opacity:0.4;cursor:not-allowed' : 'cursor:pointer'}"
                                                disabled={!wizIsAnthropic}
                                                on:click={() => { wizTransport = 'tmux'; wizTransportUserSet = true; }}>
                                            <div class="wizard-option-title">TMUX</div>
                                            <div class="wizard-option-desc">Claude CLI in tmux. Default for Anthropic.</div>
                                        </button>
                                        <button type="button" class="wizard-option" class:selected={wizTransport === 'sdk'}
                                                style="flex:1;text-align:left;padding:0.5rem 0.7rem;cursor:pointer"
                                                on:click={() => { wizTransport = 'sdk'; wizTransportUserSet = true; }}>
                                            <div class="wizard-option-title">SDK</div>
                                            <div class="wizard-option-desc">In-process Agent SDK. Required for non-Anthropic.</div>
                                        </button>
                                    </div>
                                    {#if !wizIsAnthropic}
                                        <div style="font-size:0.7rem;color:var(--gray-mid);margin-top:0.3rem">Tmux is only available with Anthropic models (claude_sdk runtime).</div>
                                    {/if}
                                </div>
                                <div>
                                    <div style="font-family:var(--font-grotesk);font-size:0.7rem;color:var(--gray-mid);text-transform:uppercase;margin-bottom:0.3rem">Isolation</div>
                                    <select class="wizard-input" style="margin:0" bind:value={wizIsolation}
                                            on:change={() => {
                                                if (wizIsolation === 'container' && wizTransport !== 'tmux') {
                                                    wizTransport = 'tmux';
                                                    wizTransportUserSet = true;
                                                    wizIsolationHint = 'Container isolation requires the tmux transport - switched automatically.';
                                                } else {
                                                    wizIsolationHint = '';
                                                }
                                            }}>
                                        <option value="local">Local (runs on daemon host)</option>
                                        <option value="container" disabled={!wizIsAnthropic}>Container (per-agent container)</option>
                                    </select>
                                    <div style="font-size:0.7rem;color:var(--gray-mid);margin-top:0.3rem">Container mode requires the container runtime enabled on the daemon host (PINKY_CONTAINER_RUNTIME); the image must provide tmux, claude, python3.</div>
                                    {#if wizIsolationHint}
                                        <div style="font-size:0.7rem;color:var(--yellow);margin-top:0.3rem">{wizIsolationHint}</div>
                                    {/if}
                                    {#if wizIsolation === 'container'}
                                        <input type="text" class="wizard-input" style="margin:0.5rem 0 0" bind:value={wizContainerImage} placeholder="registry/image:tag" autocomplete="off" spellcheck="false">
                                    {/if}
                                </div>
                            </div>
                            {/if}
                        </div>
                    {:else if wizStep === 3}
                        <div class="wizard-label">Outreach</div>
                        <div class="wizard-hint">Connect to the outside world. All optional.</div>
                        {#each ['telegram', 'discord', 'slack'] as wizPlatform}
                            {@const pLabel = wizPlatform.toUpperCase()}
                            {@const pTokens = globalBotTokens.filter(bt => bt.platform === wizPlatform)}
                            <div style="margin-bottom:1.5rem">
                                <span style="font-family:var(--font-grotesk);font-size:0.8rem;font-weight:700;color:var(--yellow)">{pLabel}</span>
                                {#if pTokens.length > 0}
                                    <select class="wizard-input" style="margin-bottom:0"
                                        value={wizPlatform === 'telegram' ? wizTelegramRef : wizPlatform === 'discord' ? wizDiscordRef : wizSlackRef}
                                        on:change={(e) => {
                                            const v = e.target.value;
                                            if (wizPlatform === 'telegram') { wizTelegramRef = v; if (v && v !== '__manual__') wizTelegramToken = ''; }
                                            else if (wizPlatform === 'discord') { wizDiscordRef = v; if (v && v !== '__manual__') wizDiscordToken = ''; }
                                            else { wizSlackRef = v; if (v && v !== '__manual__') wizSlackToken = ''; }
                                        }}>
                                        <option value="">None</option>
                                        {#each pTokens as bt}
                                            <option value={bt.id}>{bt.name}</option>
                                        {/each}
                                        <option value="__manual__">Enter manually...</option>
                                    </select>
                                {/if}
                                {#if pTokens.length === 0 || (wizPlatform === 'telegram' ? wizTelegramRef : wizPlatform === 'discord' ? wizDiscordRef : wizSlackRef) === '__manual__'}
                                    {#if wizPlatform === 'telegram'}
                                        <input type="password" class="wizard-input" bind:value={wizTelegramToken} placeholder="Bot token..." style={pTokens.length > 0 ? 'margin-top:0.25rem' : ''}>
                                    {:else if wizPlatform === 'discord'}
                                        <input type="password" class="wizard-input" bind:value={wizDiscordToken} placeholder="Discord bot token..." style={pTokens.length > 0 ? 'margin-top:0.25rem' : ''}>
                                    {:else}
                                        <input type="password" class="wizard-input" bind:value={wizSlackToken} placeholder="xoxb-..." style={pTokens.length > 0 ? 'margin-top:0.25rem' : ''}>
                                    {/if}
                                {/if}
                            </div>
                        {/each}
                    {:else if wizStep === 4}
                        <div class="wizard-label">Ready to Deploy</div>
                        <div class="wizard-summary">
                            Name: <span class="val">{wizName || '(unnamed)'}</span><br>
                            Display: <span class="val">{wizDisplayName || wizName}</span><br>
                            Brain: <span class="val">
                                {#if wizProviderRef}
                                    {(globalProviders.find(p => p.id === wizProviderRef)?.name || wizProviderRef).toUpperCase()}{wizProviderModel ? ' / ' + wizProviderModel : ''}
                                {:else if wizCustomProvider}
                                    Custom{wizProviderUrl ? ' · ' + wizProviderUrl : ''}{wizProviderModel ? ' / ' + wizProviderModel : ''}
                                {:else}
                                    {wizModel.toUpperCase()}
                                {/if}
                            </span><br>
                            Heart: <span class="val">{wizHeart.toUpperCase()}</span><br>
                            Auto-Start: <span class="val">{wizAutoStart ? 'Yes' : 'No'}</span><br>
                            Heartbeat: <span class="val">{wizHeartbeatInterval ? wizHeartbeatInterval + 's' : 'Disabled'}</span><br>
                            Outreach: <span class="val">{wizSummaryPlatforms.length ? wizSummaryPlatforms.join(', ') : 'None (local only)'}</span>
                            <br>Transport: <span class="val">{(wizIsAnthropic ? wizTransport : 'sdk').toUpperCase()}</span>
                            {#if wizIsolation === 'container'}
                            <br>Isolation: <span class="val">CONTAINER ({wizContainerImage || 'no image'})</span>
                            {/if}
                            {#if wizThinkingEffort !== 'medium'}
                            <br>Effort: <span class="val">{wizThinkingEffort.toUpperCase()}</span>
                            {/if}
                            {#if wizShowAdvanced && (wizMaxTurns || wizTimeout !== 300 || wizMaxSessions !== 5 || wizPlainTextFallback)}
                            <br>Advanced: <span class="val">
                                {[
                                    wizMaxTurns ? `${wizMaxTurns} max turns` : '',
                                    wizTimeout !== 300 ? `${wizTimeout}s timeout` : '',
                                    wizMaxSessions !== 5 ? `${wizMaxSessions} max sessions` : '',
                                    wizPlainTextFallback ? 'plain text fallback' : '',
                                ].filter(Boolean).join(', ')}
                            </span>
                            {/if}
                        </div>
                    {/if}
                </div>
                <div class="wizard-footer">
                    <button class="wizard-btn" on:click={wizardPrev}>{$_('common.back')}</button>
                    <button class="wizard-btn" on:click={closeWizard} style="color:var(--gray-mid)">{$_('common.cancel')}</button>
                    <button class="wizard-btn wizard-btn-primary" disabled={summoning} on:click={wizardNext}>{wizStep === wizTotalSteps - 1 ? (summoning ? $_('agents.wiz_summon') + '...' : $_('agents.wiz_summon')) : $_('common.next')}</button>
                </div>
            {/if}
        </div>
    </div>
{/if}

<style>
    /* Stats bar */
    .stats-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr)); gap: 0.5rem; margin-bottom: 1rem; }
    .stat-card { background: var(--surface-1); border-radius: var(--radius-lg); padding: 0.8rem 1rem; }
    .stat-label { font-family: var(--font-grotesk); font-size: 0.6rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: var(--gray-mid); }
    .stat-value { font-family: var(--font-grotesk); font-size: 1.5rem; font-weight: 700; }
    .stat-sub { font-family: var(--font-grotesk); font-size: 0.6rem; color: var(--gray-mid); }

    .agent-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 1rem; }
    .agent-card {
        display: flex; flex-direction: column; gap: 0.6rem;
        padding: 1rem 1.2rem; background: var(--surface-1); border: 1px solid var(--border);
        border-radius: var(--radius-lg); cursor: pointer; transition: all 0.15s;
    }
    .agent-card:hover { background: var(--surface-2); border-color: var(--text-muted); transform: translateY(-1px); }
    .login-expiry { font-size: 0.78rem; color: var(--text-secondary); }
    .login-expiry.soon { color: var(--tone-warning-text); }
    .login-expiry.expired { color: var(--red); }
    .agent-header { display: flex; align-items: center; gap: 0.5rem; }
    .agent-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
    .agent-name { font-family: var(--font-grotesk); font-size: 0.95rem; font-weight: 700; flex: 1; }
    .agent-status-tag { font-family: var(--font-grotesk); font-size: 0.65rem; text-transform: uppercase; letter-spacing: 0.08em; font-weight: 600; }
    .agent-work { font-size: 0.78rem; color: var(--text-secondary); min-height: 1.2em; }
    .agent-stats { display: flex; flex-direction: column; gap: 0.35rem; }
    .agent-stat { display: flex; align-items: center; gap: 0.5rem; }
    .stat-bar-wrap { flex: 1; height: 4px; background: var(--surface-3); border-radius: 2px; overflow: hidden; }
    .stat-bar { height: 100%; border-radius: 2px; transition: width 0.3s; }
    .stat-val { font-family: var(--font-grotesk); font-size: 0.7rem; font-weight: 600; min-width: 2.5rem; text-align: right; }
    .agent-meta-stats { display: flex; align-items: center; gap: 0.3rem; font-size: 0.68rem; color: var(--text-muted); }
    .meta-dot { color: var(--border); }
    .platform-tag { color: var(--tone-lilac-text); font-weight: 600; }
    .agent-tags { display: flex; gap: 0.4rem; flex-wrap: wrap; }
    .agent-model-tag { font-family: var(--font-grotesk); font-size: 0.6rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--text-muted); background: var(--surface-2); padding: 0.15rem 0.4rem; border-radius: var(--radius); }

    /* Inline detail (sessions/outreach) */
    .agent-inline-detail { border-top: 1px solid var(--surface-2); margin: 0.5rem -1.5rem; padding: 0.5rem 1.5rem; display: flex; flex-direction: column; gap: 0.3rem; }
    .outreach-row { display: flex; align-items: center; gap: 0.5rem; padding: 0.2rem 0; font-size: 0.7rem; }
    .session-row { display: flex; align-items: center; gap: 0.5rem; padding: 0.3rem 0; font-size: 0.7rem; flex-wrap: wrap; }
    .session-id { font-family: var(--font-mono); font-size: 0.7rem; font-weight: 600; min-width: 50px; }
    .context-bar { height: 4px; background: var(--gray-light); border-radius: 2px; overflow: hidden; }
    .context-fill { height: 100%; border-radius: 2px; }
    .context-fill.ctx-ok { background: var(--accent, #f5c842); }
    .context-fill.ctx-warn { background: #f97316; }

    /* Groups */
    .group-chip { display: flex; align-items: center; gap: 0.4rem; background: var(--surface-2); padding: 0.4rem 0.8rem; border-radius: var(--radius-lg); }
    .group-name { font-family: var(--font-grotesk); font-size: 0.75rem; font-weight: 600; }
    .group-count { font-size: 0.6rem; background: var(--primary-container); color: var(--on-primary-container); padding: 0.1rem 0.35rem; border-radius: 99px; }

    /* Badge additions */
    .badge-platform { background: var(--tone-info-bg); color: var(--tone-info-text); }
    .agent-actions { display: flex; gap: 0.3rem; flex-wrap: wrap; align-items: center; }

    .directive-item { display: flex; align-items: center; gap: 0.8rem; padding: 0.6rem 1rem; background: var(--surface-1); border-radius: var(--radius-lg); }
    .directive-item:nth-child(even) { background: var(--surface-2); }
    .directive-priority { font-family: var(--font-grotesk); font-size: 0.7rem; font-weight: 700; background: var(--yellow); padding: 0.1rem 0.4rem; min-width: 24px; text-align: center; border-radius: var(--radius-lg); }
    .directive-text { flex: 1; font-size: 0.88rem; }
    .directive-inactive { opacity: 0.5; text-decoration: line-through; }

    .token-item { display: flex; align-items: center; gap: 1rem; padding: 0.6rem 1rem; background: var(--surface-1); border-radius: var(--radius-lg); }
    .token-item:nth-child(even) { background: var(--surface-2); }
    .containerize-panel { display: flex; flex-direction: column; gap: 0.65rem; padding: 0.8rem 1rem; background: var(--surface-1); border-radius: var(--radius-lg); }
    .containerize-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 0.75rem; }
    .containerize-title { font-family: var(--font-grotesk); font-size: 0.85rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; }
    .containerize-sub { margin-top: 0.15rem; font-size: 0.72rem; color: var(--text-muted); overflow-wrap: anywhere; }
    .containerize-runtime { display: flex; align-items: center; gap: 0.6rem; flex-wrap: wrap; font-size: 0.72rem; color: var(--text-muted); }
    .containerize-runtime span { flex: 1; min-width: 180px; }
    .containerize-actions { display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; }
    .containerize-message { font-size: 0.72rem; color: var(--text-muted); background: var(--surface-2); border-radius: var(--radius); padding: 0.45rem 0.6rem; }
    .containerize-message.error { background: var(--tone-error-bg,#fee2e2); color: var(--tone-error-text,#991b1b); }
    .containerize-image { width: 100%; font-size: 0.78rem; }

    .wizard-overlay { position: fixed; inset: 0; background: var(--overlay-scrim); z-index: 999; display: flex; align-items: center; justify-content: center; }
    .wizard { background: var(--surface-1); color: var(--text-primary); border: none; border-radius: var(--radius-xl); max-width: 600px; width: 95%; max-height: 90vh; overflow-y: auto; }
    .wizard-header { padding: 2rem 2rem 1rem; }
    .wizard-title { font-family: var(--font-grotesk); font-size: 1.5rem; font-weight: 700; }
    .wizard-title .y { color: var(--yellow); }
    .wizard-sub { font-family: var(--font-grotesk); font-size: 0.75rem; color: var(--text-muted); margin-top: 0.3rem; }
    .wizard-progress { display: flex; gap: 0.2rem; padding: 0 2rem; margin-bottom: 1.5rem; }
    .wizard-step-dot { flex: 1; height: 4px; background: var(--text-muted); border-radius: 2px; }
    .wizard-step-dot.active { background: var(--yellow); }
    .wizard-step-dot.done { background: var(--green); }
    .wizard-body { padding: 0 2rem 2rem; }
    .wizard-label { font-family: var(--font-grotesk); font-size: 0.7rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: var(--yellow); margin-bottom: 0.5rem; }
    .wizard-hint { font-size: 0.8rem; color: var(--text-muted); margin-bottom: 1rem; }
    .wizard-id-preview { font-family: var(--font-grotesk); font-size: 0.7rem; color: var(--text-muted); margin-top: -0.7rem; margin-bottom: 0.8rem; }
    .wizard-input { font-family: var(--font-grotesk); font-size: 1rem; padding: 0.8rem 1rem; border: none; background: var(--surface-2); color: var(--text-primary); width: 100%; margin-bottom: 1rem; border-radius: var(--radius-lg); }
    .wizard-input:focus { outline: 2px solid var(--accent); }
    .wizard-options { display: grid; grid-template-columns: 1fr 1fr; gap: 0.8rem; margin-bottom: 1rem; }
    .wizard-option { padding: 1rem; border: none; background: var(--surface-2); border-radius: var(--radius-lg); cursor: pointer; text-align: center; transition: all 0.15s; }
    .wizard-option:hover { background: var(--surface-3); }
    .wizard-option.selected { background: var(--accent-soft); box-shadow: inset 0 0 0 2px var(--accent); }
    .wizard-option-title { font-family: var(--font-grotesk); font-size: 0.85rem; font-weight: 700; margin-bottom: 0.2rem; color: var(--text-primary); }
    .wizard-option-desc { font-size: 0.75rem; color: var(--text-muted); }
    .wizard-option.selected .wizard-option-desc { color: var(--accent); }
    .wizard-hearts { display: grid; grid-template-columns: 1fr 1fr; gap: 0.8rem; margin-bottom: 1rem; }
    .wizard-heart { padding: 1.2rem; border: none; background: var(--surface-2); border-radius: var(--radius-lg); cursor: pointer; transition: all 0.15s; }
    .wizard-heart:hover { background: var(--surface-3); }
    .wizard-heart.selected { background: var(--accent-soft); box-shadow: inset 0 0 0 2px var(--accent); }
    .wizard-heart-icon { font-size: 1.5rem; margin-bottom: 0.3rem; }
    .wizard-heart-name { font-family: var(--font-grotesk); font-size: 0.8rem; font-weight: 700; color: var(--text-primary); }
    .wizard-heart-desc { font-size: 0.7rem; color: var(--text-muted); margin-top: 0.2rem; }
    .wizard-heart.selected .wizard-heart-desc { color: var(--accent); }
    .wizard-footer { display: flex; justify-content: space-between; padding: 1.5rem 2rem; background: var(--surface-2); }
    .wizard-btn { font-family: var(--font-grotesk); font-size: 0.8rem; font-weight: 700; padding: 0.6rem 1.5rem; border: none; background: var(--surface-2); color: var(--text-primary); cursor: pointer; text-transform: uppercase; border-radius: var(--radius-lg); }
    .wizard-btn:hover { background: rgba(255,255,255,0.15); color: var(--accent); }
    .wizard-btn-primary { background: var(--primary-container); color: var(--on-primary-container); box-shadow: 4px 4px 0px var(--primary); }
    .wizard-btn-primary:hover { background: var(--primary-container); }
    .wizard-btn-primary:active { transform: scale(0.98); }
    .wizard-summary { font-family: var(--font-grotesk); font-size: 0.85rem; line-height: 2; }
    .wizard-summary :global(.val) { color: var(--accent); font-weight: 700; }
    .val { color: var(--yellow); font-weight: 700; }

    .btn-danger-text { background: none; border: none; color: var(--text-muted); font-size: 0.6rem; cursor: pointer; padding: 0.2rem 0.4rem; font-family: var(--font-grotesk); text-transform: uppercase; letter-spacing: 0.05em; }
    .btn-danger-text:hover { color: var(--red); }

    .btn-confirm-delete { background: var(--gray-light); color: var(--gray-mid); border: none; border-radius: var(--radius-lg); cursor: not-allowed; }
    .btn-confirm-delete.ready { background: var(--red); color: var(--white); cursor: pointer; }

    /* Detail panel tabs */
    .detail-tabs { display: flex; gap: 0.25rem; padding: 0 1rem; border-bottom: 1px solid var(--border); margin-bottom: 0.5rem; margin-top: 0.5rem; }
    .detail-tab { font-family: var(--font-grotesk); font-size: 0.75rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; padding: 0.5rem 0.75rem; border: none; background: none; color: var(--gray-mid); cursor: pointer; border-bottom: 2px solid transparent; margin-bottom: -1px; position: relative; }
    .detail-tab:hover { color: var(--text); }
    .detail-tab.active { color: var(--text); border-bottom-color: var(--accent); }
    .dirty-dot { position: absolute; top: 0.3rem; right: 0.15rem; width: 5px; height: 5px; background: var(--yellow); border-radius: 50%; }

    @media (max-width: 900px) {
        .agent-grid { grid-template-columns: 1fr; }
    }

    /* Import / OpenClaw migration wizard */
    .import-entry-grid { display: grid; grid-template-columns: 1fr; gap: 0.75rem; margin-bottom: 1rem; }
    .import-entry-card { padding: 1.2rem 1.4rem; background: var(--surface-2); border-radius: var(--radius-lg); cursor: pointer; transition: all 0.15s; border: 1px solid transparent; }
    .import-entry-card:hover { background: var(--surface-3); border-color: var(--accent); }
    .import-entry-card.import-entry-disabled { opacity: 0.45; cursor: not-allowed; }
    .import-entry-card.import-entry-disabled:hover { background: var(--surface-2); border-color: transparent; }
    .import-entry-icon { font-size: 1.4rem; margin-bottom: 0.4rem; }
    .import-entry-title { font-family: var(--font-grotesk); font-size: 0.9rem; font-weight: 700; margin-bottom: 0.2rem; }
    .import-entry-desc { font-size: 0.78rem; color: var(--text-muted); line-height: 1.4; }

    .import-dropzone { border: 2px dashed var(--surface-dim); border-radius: var(--radius-lg); padding: 2rem 1.5rem; text-align: center; cursor: pointer; transition: border-color 0.15s, background 0.15s; margin-bottom: 1rem; }
    .import-dropzone:hover { border-color: var(--text-muted); background: var(--surface-2); }
    .import-dropzone.dragover { border: 2px solid var(--accent); background: var(--surface-3); }
    .import-dropzone-icon { font-size: 2rem; margin-bottom: 0.5rem; }
    .import-dropzone-label { font-family: var(--font-grotesk); font-size: 0.9rem; font-weight: 700; margin-bottom: 0.2rem; }
    .import-dropzone-hint { font-size: 0.75rem; color: var(--text-muted); }
    .import-dropzone-file { font-family: var(--font-grotesk); font-size: 0.9rem; font-weight: 700; margin-bottom: 0.2rem; }

    .import-file-row { display: flex; align-items: center; gap: 0.75rem; margin-bottom: 0.75rem; }
    .import-file-name { font-family: var(--font-grotesk); font-size: 0.78rem; color: var(--text-muted); flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

    .import-loading { display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 3rem 0; gap: 1.2rem; }
    .import-spinner { width: 36px; height: 36px; border: 3px solid var(--surface-3); border-top-color: var(--accent); border-radius: 50%; animation: import-spin 0.8s linear infinite; }
    @keyframes import-spin { to { transform: rotate(360deg); } }
    .import-loading-text { font-family: var(--font-grotesk); font-size: 0.85rem; color: var(--text-muted); }

    .import-section { background: var(--surface-2); border-radius: var(--radius-lg); padding: 0.9rem 1rem; margin-bottom: 0.75rem; }
    .import-section-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.6rem; }
    .import-field-row { display: flex; gap: 0.75rem; padding: 0.25rem 0; border-bottom: 1px solid var(--surface-dim); font-size: 0.8rem; }
    .import-field-row:last-child { border-bottom: none; }
    .import-field-key { font-family: var(--font-grotesk); font-size: 0.72rem; font-weight: 700; color: var(--text-muted); min-width: 90px; text-transform: uppercase; letter-spacing: 0.04em; padding-top: 0.1rem; }
    .import-field-val { flex: 1; color: var(--text-primary); }
    .import-truncate { max-height: 2.6em; overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; color: var(--text-muted); font-size: 0.78rem; }
    .import-conn-row { display: flex; align-items: center; gap: 0.75rem; padding: 0.3rem 0; border-bottom: 1px solid var(--surface-dim); font-size: 0.8rem; }
    .import-conn-row:last-child { border-bottom: none; }
    .import-badge { font-family: var(--font-grotesk); font-size: 0.7rem; font-weight: 700; padding: 0.15rem 0.5rem; border-radius: 99px; cursor: default; }
    .import-count-badge { font-family: var(--font-grotesk); font-size: 0.75rem; font-weight: 700; padding: 0.15rem 0.6rem; border-radius: 99px; background: var(--surface-3); color: var(--text-muted); }
    .import-memory-sample { font-size: 0.78rem; color: var(--text-muted); padding: 0.3rem 0; border-bottom: 1px solid var(--surface-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .import-memory-sample:last-child { border-bottom: none; }
    .import-empty { font-size: 0.78rem; color: var(--text-muted); font-style: italic; }

    .import-warnings { background: rgba(251,191,36,0.1); border: 1px solid rgba(251,191,36,0.25); border-radius: var(--radius-lg); padding: 0.8rem 1rem; margin-top: 0.5rem; }
    .import-warnings-title { font-family: var(--font-grotesk); font-size: 0.78rem; font-weight: 700; color: #fbbf24; margin-bottom: 0.4rem; }
    .import-warning-item { font-size: 0.75rem; color: #fde68a; line-height: 1.6; }

    .import-error { background: rgba(239,68,68,0.12); border: 1px solid rgba(239,68,68,0.3); border-radius: var(--radius-lg); padding: 0.7rem 1rem; margin-top: 0.75rem; font-size: 0.8rem; color: var(--red, #ef4444); font-family: var(--font-grotesk); }

    .import-progress-wrap { display: flex; flex-direction: column; align-items: center; gap: 1rem; padding: 2rem 0; text-align: center; }
    .import-progress-bar-bg { width: 100%; max-width: 360px; height: 8px; background: var(--surface-3); border-radius: 99px; overflow: hidden; }
    .import-progress-bar-fill { height: 100%; background: var(--accent, #f5c842); border-radius: 99px; transition: width 0.4s; }
    .import-progress-label { font-family: var(--font-grotesk); font-size: 0.75rem; color: var(--text-muted); }

    .import-done { display: flex; flex-direction: column; align-items: center; gap: 0.75rem; padding: 2rem 0 1rem; text-align: center; }
    .import-done-icon { font-size: 2.5rem; }
    .import-done-title { font-family: var(--font-grotesk); font-size: 1.1rem; font-weight: 700; }
    .import-done-note { font-size: 0.8rem; color: var(--text-muted); max-width: 360px; }
    .import-done-warn { font-size: 0.8rem; color: #fbbf24; }
    .import-done-stat { font-size: 0.8rem; color: var(--text-muted); }
    .import-done-actions { display: flex; gap: 0.75rem; margin-top: 0.5rem; }
</style>
