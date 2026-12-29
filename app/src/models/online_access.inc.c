void MdoModelManagerSetOnlineAuthority(const MdoModelOnlineAuthority* Authority)
{g_MdoModelsOnline=Authority?*Authority:(MdoModelOnlineAuthority){0};}

const char* MdoModelLoginStateName(MdoModelLoginState State)
{
    switch(State){
    case MDO_MODEL_LOGIN_PENDING:return "pending";
    case MDO_MODEL_LOGIN_REQUIRED:return "signed_out";
    case MDO_MODEL_LOGIN_UNAVAILABLE:return "unavailable";
    default:return "ready";
    }
}

MdoModelLoginState MdoModelCatalogLoginState(const MdoModelCatalog* Catalog)
{
    if(!g_MdoModelsOnline.State)return MDO_MODEL_LOGIN_READY;
    MdoModelLoginState State=g_MdoModelsOnline.State();
    /* An old snapshot cannot prove removal after a new catalog is published. */
    if(State==MDO_MODEL_LOGIN_READY&&(!Catalog||!Catalog->LoginCatalogReady))
        return MDO_MODEL_LOGIN_PENDING;
    return State;
}

bool MdoModelCatalogCheckLogin(const MdoModelCatalog* Catalog,const char* ModelId,xllm_error* Error)
{
    const char* Id=ModelId&&*ModelId?ModelId:
        (Catalog&&Catalog->DefaultModelIndex<Catalog->ModelCount?Catalog->Models[Catalog->DefaultModelIndex].Id:"");
    const MdoModelEntry* Model=Catalog?MdoModelsLookup(Catalog,Id):NULL;
    /* Online entries are transient; saved identities survive a restart.
     * An exact personal model takes precedence over the online namespace. */
    MdoModelLoginState State=MdoModelCatalogLoginState(Catalog);
    bool AwaitingDefault=Catalog&&!Catalog->ModelCount&&!*Id&&
        (State==MDO_MODEL_LOGIN_PENDING||State==MDO_MODEL_LOGIN_UNAVAILABLE);
    bool Required=AwaitingDefault||(Model?(Model->RequiresLogin||MdoModelIsOnline(Catalog,Model->Id)):
        (!strncmp(Id,"mdo-online.",11) || MdoModelsRetiredOnlineId(Id)));
    if(!Required)return true;
    if(State==MDO_MODEL_LOGIN_READY)return true;
    /* A retained profile is structural information, not an access grant.
     * Background renewal must not reject an established route before its
     * completion boundary can wait/retry credentials. Signed-out still fails. */
    if(Model&&Catalog->LoginCatalogReady&&
        (State==MDO_MODEL_LOGIN_PENDING||State==MDO_MODEL_LOGIN_UNAVAILABLE||State==MDO_MODEL_LOGIN_REQUIRED))return true;
    const char* Kind=State==MDO_MODEL_LOGIN_PENDING?"profile_login_pending":
        State==MDO_MODEL_LOGIN_REQUIRED?"profile_login_required":"profile_login_unavailable";
    MdoModelProfileErrorInit(Error,Kind,"account model catalog is not ready");
    return false;
}

bool MdoModelManagerSetOnlineCatalog(const xvalue* Catalog)
{
    if(!g_MdoModels.Initialized)return false;
    xvalue* Next=Catalog?xrtValueClone(Catalog):NULL;if(Catalog&&!Next)return false;
    xrtMutexLock(g_MdoModels.OnlineLock);
    xrtMutexLock(g_MdoModels.Lock);xvalue* Old=g_MdoModels.OnlineCatalog;g_MdoModels.OnlineCatalog=Next;xrtMutexUnlock(g_MdoModels.Lock);
    bool Ok=MdoModelManagerReload();
    if(!Ok){xrtMutexLock(g_MdoModels.Lock);if(g_MdoModels.OnlineCatalog==Next){g_MdoModels.OnlineCatalog=Old;Old=NULL;}xrtMutexUnlock(g_MdoModels.Lock);xrtValueRelease(Next);}
    xrtValueRelease(Old);xrtMutexUnlock(g_MdoModels.OnlineLock);return Ok;
}

bool MdoModelIsOnline(const MdoModelCatalog* Catalog,const char* ModelId)
{
    const MdoModelEntry* Model=Catalog&&ModelId?MdoModelsLookup(Catalog,ModelId):NULL;
    return Model&&g_MdoModelsOnline.Acquire&&!strcmp(Model->ProviderId,"mdo-online");
}

xllm_client* MdoModelClientCreate(const MdoModelCatalog* Catalog,const MdoModelClientOptions* Options,MdoModelClientInfo* Info,xllm_error* Error)
{return MdoModelClientCreateAuth(Catalog,Options,Info,Error,NULL,NULL);}

static void MdoModelsLoginRequired(const MdoModelOnlineAuthority* Authority,xllm_error* Error)
{
    MdoModelLoginState State=Authority->State?Authority->State():MDO_MODEL_LOGIN_REQUIRED;
    /* A catalog being ready is not proof that a fresh bearer was acquired.
     * Preserve recoverable acquisition failures even in that race. Only an
     * explicitly signed-out authority needs user login. */
    MdoModelProfileErrorInit(Error,State==MDO_MODEL_LOGIN_REQUIRED?"profile_login_required":
        State==MDO_MODEL_LOGIN_PENDING?"profile_login_pending":"profile_login_unavailable",
        State==MDO_MODEL_LOGIN_REQUIRED?"account login is required":
            "account credentials are temporarily unavailable");
}

void MdoModelUnbindOnline(MdoModelBinding* Binding)
{
    if (Binding->Release) Binding->Release(&Binding->Pin,0);
    memset(Binding,0,sizeof(*Binding));
}

bool MdoModelBindOnline(MdoModelBinding* Binding,xllm_error* Error)
{
    MdoModelOnlineAuthority Authority=g_MdoModelsOnline;
    if (Binding->Release) {
        if (!xrtCancelRequested(Binding->Pin.Cancel)) return true;
        Error->eCode=XLLM_ERROR_CANCELLED;
        return false;
    }
    if (!Authority.Pin || !Authority.Release || !Authority.Pin(NULL,&Binding->Pin)) {
        MdoModelsLoginRequired(&Authority,Error);
        return false;
    }
    Binding->Release=Authority.Release;
    if (!Binding->Pin.MemberId || !Binding->Pin.Cancel || Binding->Pin.Token) {
        MdoModelUnbindOnline(Binding);
        MdoModelsLoginRequired(&Authority,Error);
        return false;
    }
    return true;
}

typedef struct MdoModelLease {
    MdoModelOnlineAuthority Authority;
    MdoModelOnlineAccess Access;
    MdoModelHeaderSet Headers;
    MdoModelManagedEndpoint Endpoint;
    void* Local;
    xllm_client* Owned;
    bool Online, Cooling;
    const char* Model;
    const char* CustomProvider;
    MdoProviderBackoff* ProbeSlot;
    char Identity[65];
    char RequestId[33];
} MdoModelLease;

/* Coordinate independent sessions behind the same custom forwarder. A
 * burst of simultaneous refusals is one incident. Stagger the first calls
 * after the server's lower bound, then leave the healthy path unrestricted. */
static uint64 MdoProviderGate(cstr Provider,uint64 Now,MdoModelLease* Attempt,uint32 RetryMs)
{
    uint8 Key[XRT_SHA256_SIZE];
    if (!Provider || !Provider[0] || !g_MdoModels.Lock || !xrtSha256(Provider,strlen(Provider),Key)) return Now;
    uint64 Ready=Now;
    MdoProviderBackoff* Slot=NULL;
    xrtMutexLock(g_MdoModels.Lock);
    for (size_t i=0;i<sizeof(g_MdoModels.Backoff)/sizeof(g_MdoModels.Backoff[0]);++i) {
        MdoProviderBackoff* E=&g_MdoModels.Backoff[i];
        if (E->Expires<=Now) { if (!Slot) Slot=E; continue; }
        if (!memcmp(Key,E->Key,sizeof(Key))) { Slot=E; break; }
    }
    if (Slot && !Attempt) {
        if (Slot->Expires<=Now) {
            memset(Slot,0,sizeof(*Slot));
            memcpy(Slot->Key,Key,sizeof(Key));
        }
        if (Now>=Slot->Until)
            Slot->DelayMs=!Slot->DelayMs ? 200u : Slot->DelayMs>=3200u ? 3200u : 2u*Slot->DelayMs;
        uint64 Until=Now+(uint64)(RetryMs>Slot->DelayMs?RetryMs:Slot->DelayMs)*1000u;
        if (Until>Slot->Until) Slot->Until=Until;
        if (Slot->Next<Slot->Until) Slot->Next=Slot->Until;
        Slot->Expires=Slot->Until+2000000u;
        Ready=Slot->Until;
    } else if (Slot && Slot->Expires>Now) {
        if (Slot->Next>Now) Ready=Slot->Next;
        else if (Slot->Probe) {
            /* A long successful stream must not block the entire provider. */
            Ready=Now+100000u;
            if (Ready>Slot->Expires) Ready=Slot->Expires;
        } else {
            Slot->Probe=Attempt;
            Attempt->ProbeSlot=Slot;
        }
    }
    xrtMutexUnlock(g_MdoModels.Lock);
    return Ready;
}

static void MdoProviderSettle(MdoModelLease* Attempt,uint64 Now)
{
    MdoProviderBackoff* Slot=Attempt->ProbeSlot;
    if (!Slot || !g_MdoModels.Lock) return;
    xrtMutexLock(g_MdoModels.Lock);
    /* The slot can have expired and been reused while the stream ran. */
    if (Slot->Probe==Attempt) {
        Slot->Probe=NULL;
        if (Slot->Next<Now+100000u) Slot->Next=Now+100000u;
    }
    Attempt->ProbeSlot=NULL;
    xrtMutexUnlock(g_MdoModels.Lock);
}

static bool MdoProviderWait(MdoModelLease* Attempt,xcancel* Cancel,uint64 Deadline,xllm_error* Error)
{
    /* No authority, provider lease, task slot or lock is held during sleep.
     * Recheck after waking in case a parallel request extended Retry-After. */
    const uint64 Stop=xllmClockUs()+60000000u;
    for (;;) {
        if (Cancel && xrtCancelRequested(Cancel)) { Error->eCode=XLLM_ERROR_CANCELLED; return false; }
        uint64 Now=xllmClockUs();
        uint64 Ready=MdoProviderGate(Attempt->CustomProvider,Now,Attempt,0);
        if (Deadline && Deadline!=XLLM_DEADLINE_NEVER && Ready>=Deadline) {
            Error->eCode=XLLM_ERROR_TIMEOUT;
            return false;
        }
        if (Ready<=Now) return true;
        if (Ready>Stop) {
            Error->eCode=XLLM_ERROR_UPSTREAM;
            Error->iHttpStatus=503;
            Error->tDiagnostics.uRetryAfterMs=(uint32)((Ready-Now+999u)/1000u);
            strcpy(Error->sProviderCode,"service_unavailable");
            return false;
        }
        while (Now<Ready) {
            if (Cancel && xrtCancelRequested(Cancel)) { Error->eCode=XLLM_ERROR_CANCELLED; return false; }
            xrtSleep(Ready-Now>25000u?25u:(uint32)((Ready-Now+999u)/1000u));
            Now=xllmClockUs();
        }
    }
}

static uint32 MdoModelLimitDelay(const xllm_error* Error)
{
    return Error->tDiagnostics.uRetryAfterMs ? Error->tDiagnostics.uRetryAfterMs : 1000u;
}

static void MdoModelLeaseFailure(void* Data, const xllm_error* Error, bool Exchanged,
    xwork_model_failure* Failure)
{
    const MdoModelLease* Lease=Data;
    if (Lease->CustomProvider && Exchanged && Error->iHttpStatus==503 &&
        !Error->tDiagnostics.bModelDataDelivered && (!strcmp(MdoModelErrorKind(Error),"service_unavailable") ||
        !strcmp(MdoModelErrorKind(Error),"upstream_rate_limited"))) {
        uint64 Now=xllmClockUs();
        uint64 Ready=MdoProviderGate(Lease->CustomProvider,Now,NULL,Error->tDiagnostics.uRetryAfterMs);
        Failure->uMinimumDelayMs=(uint32)((Ready-Now+999u)/1000u);
    }
    /* Match the shared member/model admission window. Only xwork waits. */
    if (Lease->Online && Exchanged && MdoModelsRateLimited(MdoModelErrorKind(Error)))
        Failure->uMinimumDelayMs=MdoModelLimitDelay(Error);
    if (!Lease->Online || !Lease->RequestId[0]) return;
    if (!Exchanged && MdoModelsCode(Error,"gateway_probe_unavailable")) {
        Failure->eMode=XWORK_MODEL_RETRY_RECONNECT;
    } else if (Exchanged && Error->tDiagnostics.bIdempotencyKeyPresent &&
               !Error->tDiagnostics.bModelDataDelivered &&
               ((!Error->iHttpStatus && !strcmp(MdoModelErrorKind(Error),"network")) ||
                (Error->iHttpStatus==503 && MdoModelsCode(Error,"gateway_draining")))) {
        Failure->eMode=XWORK_MODEL_RETRY_RECONNECT;
    }
}

/* Only the managed gateway supports this contract. The GET is a small,
 * cancellable check, never a generation. Admission of the subsequent POST
 * must still enforce the same unique key in case the first upload races us. */
bool MdoModelCheckReceipt(const xwork_model_route* Route, uint64 Deadline, xllm_error* Error)
{
    MdoModelLease* Lease=Route->pLease;
    if (!Lease || !Lease->Online || !Lease->RequestId[0] || !Lease->Access.Token) {
        Error->eCode=XLLM_ERROR_AUTH;
        return false;
    }
    Lease->Access.ProbeOnly=true;
    uint64 Now=xllmClockUs();
    if (Deadline && Deadline<=Now) { Error->eCode=XLLM_ERROR_TIMEOUT; return false; }
    char Authorization[4112];
    int Size=snprintf(Authorization,sizeof(Authorization),"Bearer %s",Lease->Access.Token);
    char* Url=MdoModelsOnlineJoin(Lease->Authority.Origin,"/api/v1/ai/request-status");
    if (!Url || Size<=7 || (size_t)Size>=sizeof(Authorization)) {
        Error->eCode=Url?XLLM_ERROR_AUTH:XLLM_ERROR_OUT_OF_MEMORY;
        xrtFree(Url);
        xrtSecureZero(Authorization,sizeof(Authorization));
        return false;
    }
    XS_FetchHeader Headers[]={{"Authorization",Authorization},{"Idempotency-Key",Lease->RequestId},
                              {"Cache-Control","no-store"},{"Accept","application/json"}};
    XS_FetchRequest Q={0};
    XS_FetchResponse R={0};
    Q.Size=sizeof(Q); Q.Version=XS_FETCH_REQUEST_VERSION;
    Q.Method="GET"; Q.Url=Url; Q.Headers=Headers; Q.HeaderCount=4;
    Q.Timeout=Deadline && Deadline-Now<5000000u ? Deadline-Now : 5000000u;
    Q.IdleTimeout=Q.Timeout; Q.MaxBodyBytes=4096u; Q.Cancel=Lease->Access.Cancel;
    bool Received=xsFetch(&Q,&R);
    xrtSecureZero(Authorization,sizeof(Authorization));
    xrtFree(Url);
    bool Ready=false;
    if (xrtCancelRequested(Lease->Access.Cancel)) Error->eCode=XLLM_ERROR_CANCELLED;
    else if (Deadline && xllmClockUs()>=Deadline) Error->eCode=XLLM_ERROR_TIMEOUT;
    else if (!Received || R.Status==429 || R.Status>=500) {
        Error->eCode=XLLM_ERROR_NETWORK;
        strcpy(Error->sProviderCode,"gateway_probe_unavailable");
    } else if (R.Status==404) {
        /* Existing first-party gateways predate the receipt lookup but
         * already atomically reject a repeated key with 409 or 422. */
        Ready=true;
    } else if (R.Status==401 || R.Status==403) {
        Error->eCode=XLLM_ERROR_AUTH;
        Error->iHttpStatus=R.Status;
    } else {
        xvalue* Root=R.Status==200 && R.Body ?
            xrtJsonParse(xrtStrViewN((cstr)R.Body,R.BodySize)) : NULL;
        const xvalue* Data=Root?xrtValueObjectGet(Root,XRT_STR_LITERAL("data")):NULL;
        xstrview Key={0},State={0};
        uint64 Code=1;
        bool Match=Data && MdoModelsUnsigned(xrtValueObjectGet(Root,XRT_STR_LITERAL("code")),&Code) && !Code &&
            MdoModelsString(xrtValueObjectGet(Data,XRT_STR_LITERAL("key")),&Key) &&
            MdoModelsViewEqual(Key,Lease->RequestId) &&
            MdoModelsString(xrtValueObjectGet(Data,XRT_STR_LITERAL("state")),&State) && State.Size;
        bool HasReceipt=Match && xrtValueObjectHas(Data,XRT_STR_LITERAL("request_id"));
        Ready=Match && !HasReceipt && MdoModelsViewEqual(State,"absent");
        xrtValueRelease(Root);
        if (!Ready) {
            Error->eCode=XLLM_ERROR_UPSTREAM;
            strcpy(Error->sProviderCode,HasReceipt?"request_already_exists":"request_unconfirmed");
            strcpy(Error->sMessage,"Check the original request before continuing.");
        }
    }
    xsFetchResponseUnit(&R);
    if (Ready) Lease->Access.ProbeOnly=false;
    return Ready;
}

static void MdoModelLeaseRelease(void* Data, xllm_result Result,
    const xllm_usage* Usage, uint64_t EstimatedOutput, const xllm_error* Error)
{
    MdoModelLease* Lease = Data;
    (void)Result; (void)Usage; (void)EstimatedOutput;
    if (Lease->ProbeSlot) MdoProviderSettle(Lease,xllmClockUs());
    xllmClientDestroy(Lease->Owned);
    MdoHeadersRelease(&Lease->Headers);
    if (Lease->Local) g_MdoModelsLocal.End(Lease->Local);
    if (Lease->Online) {
        cstr Kind = MdoModelErrorKind(Error);
        int Status = Error ? Error->iHttpStatus : 0;
        if (!Lease->Cooling && MdoModelsRateLimited(Kind)) {
            uint64 Now = xllmClockUs();
            uint32 Delay = MdoModelLimitDelay(Error);
            (void)MdoModelsCooldown(Lease->Access.MemberId,
                !strcmp(Kind, "concurrency_limit") ? "" : Lease->Model, Now,
                Now + (uint64)Delay * 1000u);
        }
        if (Status==403 && !strcmp(Kind,"login_required")) Status=401;
        else if (Status==401 && strcmp(Kind,"authentication_failed") && strcmp(Kind,"login_required")) Status=0;
        Lease->Authority.Release(&Lease->Access,Status);
    }
    xrtSecureZero(Lease,sizeof(*Lease));
    xrtFree(Lease);
}

bool MdoModelAcquireRoute(const MdoModelCatalog* Catalog, xllm_client* Borrowed,
    const MdoModelClientOptions* Options, xcancel* Cancel, uint64 Deadline, uint64* Member,
    xwork_model_route* Route, xllm_error* Error)
{
    xllmErrorInit(Error);
    if (!Route || !Options || !Catalog) {
        MdoModelsProfileError(Error,"model route requires catalog and options");
        return false;
    }
    const MdoModelEntry* Model = Options->ModelId && Options->ModelId[0] ?
        MdoModelsLookup(Catalog,Options->ModelId) : Catalog->DefaultModelIndex < Catalog->ModelCount ?
            &Catalog->Models[Catalog->DefaultModelIndex] : NULL;
    if (!Model) {
        MdoModelProfileErrorInit(Error,"profile_model_missing","model was not found");
        return false;
    }
    if (Cancel && xrtCancelRequested(Cancel)) { Error->eCode=XLLM_ERROR_CANCELLED; return false; }
    if (Deadline && Deadline!=XLLM_DEADLINE_NEVER && xllmClockUs()>=Deadline) {
        Error->eCode=XLLM_ERROR_TIMEOUT;
        return false;
    }
    MdoModelLease* Lease=xrtCalloc(1,sizeof(*Lease));
    if (!Lease) { Error->eCode=XLLM_ERROR_OUT_OF_MEMORY; return false; }
    Route->pLease=Lease;
    Route->Release=MdoModelLeaseRelease;
    Route->OnFailure=MdoModelLeaseFailure;
    Route->bAllowOptionalControls=true;
    Route->bHasTemperature=Model->HasTemperature;
    Route->fTemperature=Model->Temperature;
    Lease->Model=Model->Id;
    if (MdoModelIsOnline(Catalog,Model->Id)) {
        Lease->Authority=g_MdoModelsOnline;
        if (!Lease->Authority.Release || !Lease->Authority.Acquire(Cancel,Deadline,&Lease->Access)) {
            if (Cancel && xrtCancelRequested(Cancel)) Error->eCode=XLLM_ERROR_CANCELLED;
            else if (Deadline && xllmClockUs()>=Deadline) Error->eCode=XLLM_ERROR_TIMEOUT;
            else MdoModelsLoginRequired(&Lease->Authority,Error);
            return false;
        }
        Lease->Online=true;
        if (Member) *Member=Lease->Access.MemberId;
        uint64 Now=xllmClockUs();
        uint64 Ready=MdoModelsCooldown(Lease->Access.MemberId,Model->Id,Now,0);
        uint64 Shared=MdoModelsCooldown(Lease->Access.MemberId,"",Now,0);
        if (Shared>Ready) Ready=Shared;
        if (Ready>Now) {
            Lease->Cooling=true;
            Error->eCode=XLLM_ERROR_RATE_LIMIT;
            Error->tDiagnostics.uRetryAfterMs=(uint32)((Ready-Now+999u)/1000u);
            return false;
        }
        if (Lease->Access.MemberId)
            snprintf(Lease->Identity,sizeof(Lease->Identity),"mdo-online/member/%llu",
                (unsigned long long)Lease->Access.MemberId);
        if (Options->RequestId) {
            if (!Lease->Access.MemberId || strlen(Options->RequestId)!=32u ||
                strspn(Options->RequestId,"0123456789abcdef")!=32u) {
                Error->eCode=XLLM_ERROR_INVALID_ARGUMENT;
                return false;
            }
            memcpy(Lease->RequestId,Options->RequestId,33u);
            Lease->Headers.Fields[0]=(xllm_header){"Idempotency-Key",Lease->RequestId};
            Route->pHeaders=Lease->Headers.Fields;
            Route->iHeaderCount=1;
        }
        Route->pCancel=Lease->Access.Cancel;
        Route->iMaxRequestBodyBytes=32u*1024u*1024u;
        Route->pClient=Lease->Owned=MdoModelClientCreateAuth(Catalog,Options,NULL,Error,Lease->Access.Token,NULL);
    } else if (MdoModelsLocalOwned(Model->Id)) {
        char Why[512]={0};
        if (!g_MdoModelsLocal.Begin(Model->Id,Cancel,Deadline,&Lease->Endpoint,&Route->pCancel,&Lease->Local,Why)) {
            MdoModelProfileErrorInit(Error,"profile_local_model_stopped",Why);
            return false;
        }
        Route->pClient=Lease->Owned=MdoModelClientCreateAuth(Catalog,Options,NULL,Error,NULL,&Lease->Endpoint);
        xrtSecureZero(Lease->Endpoint.Key,sizeof(Lease->Endpoint.Key));
        Route->sModel=Lease->Endpoint.Alias;
    } else {
        Lease->CustomProvider=Model->ProviderId;
        if (!MdoProviderWait(Lease,Cancel,Deadline,Error)) return false;
        if (!MdoHeadersPrepare(Catalog,Options,Lease->Identity,&Lease->Headers,Error)) return false;
        Route->pHeaders=Lease->Headers.Fields;
        Route->iHeaderCount=Lease->Headers.Count;
        Route->pClient=Borrowed;
        if (!Borrowed) Route->pClient=Lease->Owned=MdoModelClientCreate(Catalog,Options,NULL,Error);
    }
    if (Lease->Identity[0]) Route->sReplayIdentity=Lease->Identity;
    return Route->pClient!=NULL;
}

/* Non-agent operations such as the settings probe perform one exchange. */
xllm_result MdoModelGenerate(const MdoModelCatalog* Catalog, xllm_client* Borrowed,
    const MdoModelClientOptions* Options, const xllm_request* Request,
    const xllm_stream_callbacks* Callbacks, xllm_response** Response, xllm_error* Error)
{
    xllm_error Detail;
    xwork_model_route Route={0};
    xllm_result Result=XLLM_RESULT_ERROR;
    if (!Error) Error=&Detail;
    if (Response) *Response=NULL;
    if (!Request || !Response) {
        MdoModelsProfileError(Error,"model request and response are required");
        return Result;
    }
    if (MdoModelAcquireRoute(Catalog,Borrowed,Options,Request->pCancel,Request->uDeadline,NULL,&Route,Error)) {
        xllm_request View=*Request;
        if (Route.sModel) View.sModel=(char*)Route.sModel;
        if (Route.pCancel) View.pCancel=Route.pCancel;
        if (Route.sReplayIdentity) snprintf(View.sReplayIdentity,sizeof(View.sReplayIdentity),"%s",Route.sReplayIdentity);
        if (Route.iHeaderCount) { View.pExtraHeaders=Route.pHeaders; View.iExtraHeaderCount=Route.iHeaderCount; }
        View.iMaxRequestBodyBytes=Route.iMaxRequestBodyBytes;
        View.bAllowOptionalControls=true;
        View.uAttemptLimit=1;
        Result=xllmClientComplete(Route.pClient,&View,Callbacks,Response,Error);
    } else if (Error->eCode==XLLM_ERROR_CANCELLED) Result=XLLM_RESULT_CANCELLED;
    else if (Error->eCode==XLLM_ERROR_TIMEOUT) Result=XLLM_RESULT_TIMEOUT;
    if (Route.Release) Route.Release(Route.pLease,Result,*Response?&(*Response)->tUsage:NULL,0u,Error);
    return Result;
}
