/* 字段来自固定执行体的真实Go类型。 */
typedef struct { const char *name; unsigned offset, bytes, kind; } Field;
static const Field fields_0[] = {{"Model",8,4,4},{"InputTokens",16,8,4},{"OutputTokens",24,8,4},{"ThinkingOutputTokens",32,8,4},{"ResponseOutputTokens",40,8,4},{"CacheWriteTokens",48,8,4},{"CacheReadTokens",56,8,4},{"ApiProvider",64,4,4},{"MessageId",72,16,1},{"ResponseHeader",88,8,8},{"ResponseId",96,16,1},{"ProviderAssignedMessageId",112,16,1},{"ServiceTier",128,16,1},{"PromptTokensDetails",144,24,7},{"CacheTokensDetails",168,24,7},{"CandidatesTokensDetails",192,24,7},{"ToolUsePromptTokensDetails",216,24,7}};
#define COUNT_0 (sizeof(fields_0)/sizeof(fields_0[0]))
static const Field fields_1[] = {{"Id",8,16,1},{"Name",24,16,1},{"ArgumentsJson",40,16,1},{"InvalidJsonStr",56,16,1},{"InvalidJsonErr",72,16,1},{"ThoughtSignature",88,16,1},{"ThinkingSignature_base64",104,24,2},{"OriginalArgumentsJson",128,16,1},{"OriginalName",144,16,1},{"FunctionCallParts",160,24,7}};
#define COUNT_1 (sizeof(fields_1)/sizeof(fields_1[0]))
static const Field fields_2[] = {{"MessageId",0,16,1},{"DeltaText",32,16,1},{"DeltaTokens",144,4,4},{"StopReason",152,4,4},{"DeltaToolCalls",120,24,6},{"Usage",160,8,5},{"DeltaRawGeneration",48,16,1},{"DeltaThinking",64,16,1},{"DeltaRawThinking",80,16,1},{"DeltaSignature_base64",96,24,2},{"ThinkingRedacted",148,1,3},{"LatencyNanos",168,8,4},{"CitationMetadata",176,8,8},{"SherlogLink",192,16,1},{"TraceId",208,16,1},{"StopMessage",224,16,1},{"ConsumedCredits",240,24,7},{"ResponseModel",264,16,1},{"ProviderAssignedMessageId",16,16,1},{"DeltaCustomExtensions",328,8,8}};
#define COUNT_2 (sizeof(fields_2)/sizeof(fields_2[0]))
/* 1.5.20 按实际 transport Recv 与 ccpa.ResponseStream 两层分别观察。 */
static const unsigned long sites[4] = {0xad626f2,0x921a776,0x921a685,0x922be09};
static const unsigned char expected_0[] = {0x48,0x89,0x9c,0x24,0x88,0x0,0x0,0x0};
static const unsigned char expected_1[] = {0x48,0x85,0xdb,0x74,0x6e,0x48,0x89,0x4c};
static const unsigned char expected_2[] = {0x84,0xc0,0x74,0x23,0x90,0x90,0xbb,0xff};
static const unsigned char expected_3[] = {0x48,0x85,0xdb,0xf,0x84,0x6d,0xff,0xff};
