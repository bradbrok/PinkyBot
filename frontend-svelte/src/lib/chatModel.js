// Only the live switch can authorize a fallback write. Keep UI refreshes outside this path.
export async function saveChatModel({ api, agent, model, isCurrent, getLastSavedModel }) {
    const path = `/agents/${agent}`;

    async function reload(error) {
        if (!isCurrent()) return;
        let saved;
        try {
            saved = (await api('GET', path)).model ?? '';
        } catch {
            // Keep the original error and the last value read from the agent.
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
            await api('PUT', path, { model });
        } catch (saveError) {
            return reload(saveError);
        }
        if (isCurrent()) return { message: `Model set to ${model} (takes effect on next session)` };
        return;
    }

    if (!isCurrent()) return;
    if (result.restarted || result.applied === 'restarted') {
        const detail = result.old_turns == null
            ? '' : ` for new context window (${result.old_turns} turns saved)`;
        return { message: `Model changed to ${model} — session restarted${detail}`, restarted: true };
    }
    if (result.applied === 'pending_restart') {
        return { message: `Model set to ${model} — session busy, applies on next restart` };
    }
    if (result.applied === 'saved') {
        return { message: `Model ${model} saved (takes effect on next session)` };
    }
    return { message: `Model switched to ${model} (mid-session, no restart needed)` };
}
