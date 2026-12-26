/* Cross-round observations are bounded and contain no tool output. The
 * within-run repetition guard and live task handles remain owned by xwork. */
static void MdoGoalResetBlock(MdoGoal* Goal)
{
    Goal->Blocker[0] = 0;
    Goal->BlockRounds = 0;
}

static void MdoGoalResetProgress(MdoGoal* Goal)
{
    MdoGoalResetBlock(Goal);
    Goal->WaitTask = 0;
    Goal->Observations[0] = 0;
}

static bool MdoGoalObserve(MdoGoal* Goal, const MdoSessionEventInfo* Event)
{
    cstr Name = Event->ToolName, Text = Event->Text;
    if (!Name || !*Name || !Text || !*Text || !strcmp(Name, "goal") ||
        !strcmp(Name, "wait") || !strcmp(Name, "status") ||
        !strcmp(Name, "update_plan")) return false;
    /* Do not count elapsed time or a new artifact path as changed stdout. */
    char* Normalized = NULL;
    if (!strcmp(Name, "exec")) {
        cstr Json = strchr(Text, '{');
        xvalue* Receipt = Json ? xrtJsonParse(xrtStrView(Json)) : NULL;
        if (Receipt && xrtValueType(Receipt) == XVALUE_OBJECT) {
            xrtValueObjectRemove(Receipt, XRT_STR_LITERAL("duration_ms"));
            const char* Streams[] = {"stdout", "stderr"};
            for (size_t i=0; i<2; ++i) {
                xvalue* Stream=xrtValueObjectEdit(Receipt,xrtStrView(Streams[i]));
                if (Stream && xrtValueType(Stream)==XVALUE_OBJECT) {
                    xrtValueObjectRemove(Stream, XRT_STR_LITERAL("path"));
                    xrtValueObjectRemove(Stream, XRT_STR_LITERAL("native_path"));
                }
            }
            Normalized=xrtJsonStringify(Receipt,false,NULL);
        }
        xrtValueRelease(Receipt);
        if (Normalized) Text = Normalized;
        else xrtClearError();
    }
    xsha256 Hash;
    uint8 Bytes[32];
    xrtSha256Init(&Hash);
    bool Ok = xrtSha256Update(&Hash, Name, strlen(Name)+1u) &&
        xrtSha256Update(&Hash, Text, strlen(Text)) && xrtSha256Final(&Hash, Bytes);
    xrtFree(Normalized);
    if (!Ok) return false;
    static const char Hex[] = "0123456789abcdef";
    char Key[16];
    for (size_t n=0; n<8u; ++n) {
        Key[n*2u] = Hex[Bytes[n] >> 4];
        Key[n*2u+1u] = Hex[Bytes[n] & 15];
    }
    size_t Used = strlen(Goal->Observations);
    for (size_t n=0; n<Used; n+=16u)
        if (!memcmp(Goal->Observations+n, Key, sizeof(Key))) return false;
    if (Used == sizeof(Goal->Observations)-1u) {
        Used -= sizeof(Key);
        memmove(Goal->Observations, Goal->Observations+sizeof(Key), Used);
    }
    memcpy(Goal->Observations+Used, Key, sizeof(Key));
    Goal->Observations[Used+sizeof(Key)] = 0;
    return true;
}

typedef enum MdoGoalTaskState {
    MDO_GOAL_TASK_UNAVAILABLE, MDO_GOAL_TASK_MISSING, MDO_GOAL_TASK_ACTIVE, MDO_GOAL_TASK_DONE
} MdoGoalTaskState;

static MdoGoalTaskState MdoGoalTask(cstr Project, cstr Session, uint64 Id)
{
    xwork_runtime* Runtime = MdoBootstrapRuntime();
    char Relative[MDO_SESSION_PATH_CAPACITY];
    int Size = snprintf(Relative, sizeof(Relative), "sessions/%s/%s/snapshot.json", Project, Session);
    if (!Runtime || Size<=0 || (size_t)Size>=sizeof(Relative)) return MDO_GOAL_TASK_UNAVAILABLE;
    char* Path = MdoHomeExternalPath(Relative);
    if (!Path) return MDO_GOAL_TASK_UNAVAILABLE;
    xwork_error Error = {0};
    xwork_task_snapshot* Tasks = xworkRuntimeTaskSnapshot(Runtime, 0u, &Error);
    MdoGoalTaskState State = Tasks ? MDO_GOAL_TASK_MISSING : MDO_GOAL_TASK_UNAVAILABLE;
    xwork_task_info Info;
    xworkTaskInfoInit(&Info);
    if (Tasks && xworkTaskSnapshotFind(Tasks, Id, &Info) && Info.sOwnerSession &&
        !strcmp(Info.sOwnerSession, Path) && Info.eKind != XWORK_TASK_SCHEDULED)
        State = Info.eState == XWORK_TASK_PENDING || Info.eState == XWORK_TASK_RUNNING ?
            MDO_GOAL_TASK_ACTIVE : MDO_GOAL_TASK_DONE;
    if (Tasks) xworkTaskSnapshotRelease(Tasks);
    xrtFree(Path);
    return State;
}

static bool MdoGoalProof(xstrview Text)
{
    static const char* const Labels[] = {"ok","done","complete","completed","success",
        "passed","verified","true","yes","已完成","完成","通过","已验证","成功"};
    Text = xrtStrTrim(Text);
    while (Text.Size && strchr(".!", Text.Data[Text.Size-1u])) --Text.Size;
    Text = xrtStrTrim(Text);
    if (!Text.Size) return false;
    for (size_t i=0; i<sizeof(Labels)/sizeof(*Labels); ++i)
        if (xrtStrCaseEqual(Text,xrtStrView(Labels[i]))) return false;
    return true;
}

/* One proof per nonblank criterion line. The host can check shape and
 * scope, not the truth of arbitrary natural-language assertions. */
static bool MdoGoalAudit(const xvalue* Input, cstr Criteria, char Evidence[MDO_GOAL_NOTE+1u])
{
    size_t Count = 0;
    for (cstr p=Criteria; *p;) {
        p += strspn(p, " \t\r\n");
        if (*p) ++Count;
        p += strcspn(p, "\r\n");
    }
    const xvalue* Checks = xrtValueObjectGet(Input, XRT_STR_LITERAL("checks"));
    if (!Count) return (!Checks || (xrtValueType(Checks)==XVALUE_ARRAY && !xrtValueCount(Checks))) &&
        MdoGoalProof(xrtStrView(Evidence));
    if (!Checks || xrtValueType(Checks)!=XVALUE_ARRAY || xrtValueCount(Checks)!=Count) return false;
    size_t Used = strlen(Evidence);
    for (size_t i=0; i<Count; ++i) {
        xstrview Proof;
        if (!xrtValueGetString(xrtValueArrayGet(Checks,i), &Proof) ||
            !Proof.Size || Proof.Size>MDO_GOAL_NOTE || memchr(Proof.Data,0,Proof.Size) ||
            !xrtUtf8Valid(Proof, NULL) || !MdoGoalProof(Proof)) return false;
        int n=snprintf(Evidence+Used, MDO_GOAL_NOTE+1u-Used, "\n[%u] %.*s",
            (unsigned)(i+1u),(int)Proof.Size,Proof.Data);
        if (n<=0 || (size_t)n>MDO_GOAL_NOTE-Used) return false;
        Used+=(size_t)n;
    }
    return true;
}
