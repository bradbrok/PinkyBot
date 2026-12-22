// Only the live switch can authorize a fallback write. Keep UI refreshes outside this path.
export async function saveChatModel({ api, agent, model, isCurrent, getLastSavedModel }) {
    const path = `/agents/${agent}`;

    async function reload(error) {
        if (!isCurrent()) return;
        let saved;
        try {
            saved = (await api('GET', path)).model ?? '';
        } catch {
            // Keep the original error and the last confirmed model.
        }
        if (!isCurrent()) return;
        const reason = `Failed to update model: ${error.message}`;
        return {
            model: saved ?? getLastSavedModel(),
            error: saved === model ? `${reason}, but ${model} is saved for the next session` : reason,
        };
    }

    let result;
    try {
        result = await api('POST', `${path}/streaming/model`, { model });
    } catch (error) {
        if (!isCurrent()) return;
        if (error.status !== 404) return reload(error);
        try {
            result = await api('PUT', path, { model });
        } catch (saveError) {
            return reload(saveError);
        }
        if (!isCurrent()) return;
        const saved = result?.model ?? model;
        return { model: saved, message: `Model set to ${saved} (takes effect on next session)` };
    }

    if (!isCurrent()) return;
    const confirmed = result.model ?? model;
    if (result.restarted || result.applied === 'restarted') {
        const detail = result.old_turns == null
            ? '' : ` for new context window (${result.old_turns} turns saved)`;
        return {
            model: confirmed, restarted: true,
            message: `Model changed to ${confirmed} — session restarted${detail}`,
        };
    }
    if (result.applied === 'pending_restart') {
        return { model: confirmed, message: `Model set to ${confirmed}, applies on next restart` };
    }
    if (result.applied === 'saved') {
        return { model: confirmed, message: `Model ${confirmed} saved (takes effect on next session)` };
    }
    return {
        model: confirmed,
        message: `Model switched to ${confirmed} (mid-session, no restart needed)`,
    };
}

// A poll can overlap either end of a save. Only an uninterrupted idle poll
// can update the picker and the fallback for a failed reload.
export function createModelPicker({ api, onChange }) {
    let saveSeq = 0;
    let saving = false;
    let lastSavedModel = '';

    function confirm(model) {
        saving = false;
        lastSavedModel = model ?? '';
        onChange(lastSavedModel, false);
    }

    return {
        reset(model) {
            saveSeq++;
            confirm(model);
        },
        startPoll() {
            const seq = saveSeq;
            return model => {
                if (!saving && seq === saveSeq) confirm(model);
            };
        },
        async save({ agent, model, isCurrent }) {
            saveSeq++;
            saving = true;
            onChange(model, true);
            let result;
            try {
                result = await saveChatModel({
                    api, agent, model, isCurrent,
                    getLastSavedModel: () => lastSavedModel,
                });
                if (isCurrent()) return result;
            } finally {
                saveSeq++;
                if (isCurrent()) confirm(result?.model ?? lastSavedModel);
            }
        },
    };
}
