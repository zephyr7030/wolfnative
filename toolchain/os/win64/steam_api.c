/* steam_api64: there is no Steam client on the target, and the layer says so.
 *
 * Initialization fails, no user is logged on, nothing is owned, and every interface accessor returns NULL, as the Steamworks SDK
 * documents for a process without a running client.  RestartAppIfNecessary returns 1 for the same reason: the program was not
 * started through Steam.  A program that treats Steam as optional goes on without it; one that requires Steam ends here, and
 * running it takes a build by its developer that does not depend on Steam. */
#include "win64.h"

#include <stdio.h>

static void report(const char *call, const char *answer)
{
    fprintf(stderr, "x2 steam: %s -> %s (no Steam client on this platform)\n", call, answer);
}

static void h_Init(CPU *c) { report("SteamAPI_Init", "false"); x2_hle_return(c, 0); }

/* SteamErrMsg is char[1024]; the result is k_ESteamAPIInitResult_NoSteamClient */
static void init_ex(CPU *c, uint64_t message)
{
    static const char text[] = "Steam is not available on this platform";
    report("SteamAPI_InitEx", "no client");
    if (message) for (size_t i = 0; i < sizeof text; i++) wr8(message + i, (uint8_t)text[i]);
    x2_hle_return(c, 2);
}
/* SteamInternal_SteamAPI_Init(const char *versions, SteamErrMsg *message), SteamAPI_InitFlat(SteamErrMsg *message) */
static void h_InitInternal(CPU *c) { init_ex(c, c->rdx); }
static void h_InitFlat(CPU *c) { init_ex(c, c->rcx); }

static void h_Restart(CPU *c) { report("SteamAPI_RestartAppIfNecessary", "true"); x2_hle_return(c, 1); }

/* void *SteamInternal_ContextInit(void *data): data is { init function, counter, context }; the context stays zero, so the
 * accessors the SDK's headers build on it return NULL. */
static void h_ContextInit(CPU *c) { x2_hle_return(c, c->rcx ? c->rcx + 16 : 0); }

/* Callback registration without a client does nothing; accessors, handles and state queries are all 0. */
static void h_Zero(CPU *c) { x2_hle_return(c, 0); }

#define ZERO(name) { "steam_api64.dll", name, h_Zero }
const x2_hle_entry x2_win64_hle_steam[] = {
    { "steam_api64.dll", "SteamAPI_Init", h_Init },
    { "steam_api64.dll", "SteamAPI_InitSafe", h_Init },
    { "steam_api64.dll", "SteamAPI_InitFlat", h_InitFlat },
    { "steam_api64.dll", "SteamInternal_SteamAPI_Init", h_InitInternal },
    { "steam_api64.dll", "SteamInternal_ContextInit", h_ContextInit },
    { "steam_api64.dll", "SteamAPI_RestartAppIfNecessary", h_Restart },
    ZERO("SteamAPI_Shutdown"), ZERO("SteamAPI_RunCallbacks"), ZERO("SteamAPI_ReleaseCurrentThreadMemory"),
    ZERO("SteamAPI_RegisterCallback"), ZERO("SteamAPI_UnregisterCallback"),
    ZERO("SteamAPI_RegisterCallResult"), ZERO("SteamAPI_UnregisterCallResult"),
    ZERO("SteamAPI_IsSteamRunning"), ZERO("SteamAPI_GetHSteamUser"), ZERO("SteamAPI_GetHSteamPipe"),
    ZERO("SteamInternal_CreateInterface"), ZERO("SteamInternal_FindOrCreateUserInterface"),
    ZERO("SteamUtils"), ZERO("SteamUserStats"), ZERO("SteamApps"), ZERO("SteamUser"), ZERO("SteamFriends"), ZERO("SteamClient"),
    ZERO("SteamRemoteStorage"), ZERO("SteamMatchmaking"), ZERO("SteamNetworking"),
    { 0, 0, 0 },
};
