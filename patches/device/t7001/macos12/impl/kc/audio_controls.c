/*
 * 音频控件（kc/audio_controls.py）。喇叭硬件音量：iOS 的 Speaker 设备（MAX98721 功放）只有静音没有音量，iOS 在用户态做软件音量；
 * macOS 只有设备带音量控件时才给滑块/音量键。这里给 Speaker 加一个 IOAudio2 音量控件，值直接是功放增益码。
 *
 * 功放：寄存器 0x2D 低 5 位是增益码（高 3 位保留），0 = 静音（驱动静音时就写 0）。驱动按每颗功放一项的配置表
 * （amp+0x1c8，每项 0x10 字节，第 1 字节是增益码；项数 amp+0x1c0）写增益，静音切换、上电都会按表重写，
 * 所以改表再调驱动自己的"按表写增益"函数（AMP_APPLY_GAIN），静音/上电后音量也保持。上限取 iOS 出厂表值 0x16。
 *
 * 发布：给 device UID 为 "Speaker" 的设备的 "controls" 追加音量控件字典，HAL 从 IORegistry 读控件。
 *       init 里首次 publishControls 时设备还没 UID/名字/provider，所以在 init 设完 UID 后再补一次；
 *       之后的重发布在 publishControls 中点（setProperty 之前）追加。
 * 耳机（Codec）的控件修正见 fix_codec，同样在这两个发布点做。
 * 设值：AppleEmbeddedAudioDevice::setControlValue 入口，是本控件 ID 就改功放、不进原函数。
 * 开机增益表压到上限：见 clamp_gain（功放比音频设备晚注册，在几个钩子里都试，先找到功放的那次生效）。
 */
/* 整个文件按 minsize 编译：__PLK_TEXT_EXEC 空闲代码空间紧张（lse_emul 要一整块 0x214a） */
#pragma clang attribute push (__attribute__((minsize)), apply_to = function)
typedef unsigned char uint8_t;
typedef unsigned int uint32_t;
typedef unsigned long long uint64_t;
typedef long long int64_t;

#define kIOReturnSuccess 0
#define PASS 0ULL
#define RET(v) ((1ULL << 32) | (uint32_t)(v))

#define SPK_CONTROL_ID 0x5256          /* 'RV'，避开驱动自己的 300..450 */
#define GAIN_MIN 1                     /* 0 是静音，交给已有的静音控件 */
/* 上限：iOS 出厂表值是 0x16，但 macOS 下没有 iPadOS 的扬声器保护（I/V 回采、调音 EQ、限幅都不跑），
 * 满量程低频可能损坏喇叭；先压到 0x10（约 -6 dB，功率约 1/4），等有了保护守护进程再放开。 */
#define GAIN_MAX 0x10
#define FOURCC(a, b, c, d) (((uint32_t)(a) << 24) | ((uint32_t)(b) << 16) | ((uint32_t)(c) << 8) | (uint32_t)(d))

extern void *ZN9IOService15serviceMatchingEPKcP12OSDictionary(const char *, void *);
extern void *ZN9IOService19copyMatchingServiceEP12OSDictionary(void *);
extern void *ZN12OSDictionary12withCapacityEj(uint32_t);
extern int ZN12OSDictionary9setObjectEPKcPK15OSMetaClassBase(void *, const char *, const void *);
extern void *ZN8OSNumber10withNumberEyj(uint64_t, uint32_t);
extern void *ZN7OSArray12withCapacityEj(uint32_t);
extern int ZN7OSArray9setObjectEPK15OSMetaClassBase(void *, const void *);
extern void ZNK8OSObject7releaseEv(const void *);
extern void *ZNK15IORegistryEntry11getPropertyEPKc(const void *, const char *);
extern int ZNK8OSString9isEqualToEPKc(const void *, const char *);
extern const void *ZN15OSMetaClassBase12safeMetaCastEPKS_PK11OSMetaClass(const void *, const void *);
extern char ZN8OSString10gMetaClassE[];
extern char ZN7OSArray10gMetaClassE[];
extern char ZN8OSNumber10gMetaClassE[];
extern char ZN12OSDictionary10gMetaClassE[];
extern void *ZNK12OSDictionary9getObjectEPKc(const void *, const char *);
extern uint32_t ZNK8OSNumber18unsigned32BitValueEv(const void *);
extern uint32_t ZNK7OSArray8getCountEv(const void *);
extern void *ZNK7OSArray9getObjectEj(const void *, uint32_t);
extern void ZN7OSArray12removeObjectEj(void *, uint32_t);
extern void *ZN8OSString11withCStringEPKc(const char *);
extern int ZN15IORegistryEntry11setPropertyEPKcS1_(void *, const char *, const char *);
extern void ZN7OSArray15flushCollectionEv(void *);
extern int ZN15IORegistryEntry11setPropertyEPKcP8OSObject(void *, const char *, void *);
extern int ZN15IORegistryEntry11setPropertyEPKcyj(void *, const char *, uint64_t, uint32_t);
extern void ZN15IORegistryEntry14removePropertyEPKc(void *, const char *);
extern int REQUEST_CONFIG_CHANGE(void *device, uint32_t type, uint32_t arg, uint64_t a, uint64_t b);
extern int AMP_APPLY_GAIN(void *amp);
/* AppleEmbeddedAudioDevice 多值设控件：in = {控件 ID, 值...}，size 字节；gate 里设值并下发 codec，*outSize 不够就不回拷 */
extern int PUBLISH_CONTROLS(void *device, void *unused);
extern int SET_CONTROL_VALUES(void *device, const uint32_t *in, void *out, uint64_t size, uint64_t *outSize);

static void *find_amp(void)
{
	void *match = ZN9IOService15serviceMatchingEPKcP12OSDictionary("AppleMAX98721Amp", 0);
	void *amp;

	if (match == 0) {
		return 0;
	}
	amp = ZN9IOService19copyMatchingServiceEP12OSDictionary(match);
	ZNK8OSObject7releaseEv(match);
	return amp;
}

static uint8_t *gain_table(void *amp, uint32_t *count)
{
	*count = *(uint32_t *)((char *)amp + 0x1c0);
	return *(uint8_t **)((char *)amp + 0x1c8);
}

/*
 * 增益表里高于 GAIN_MAX 的项压到 GAIN_MAX（只降不升，重复调用无副作用）。开机时表是设备树 speaker-config 的
 * 出厂值（0x16），驱动每次给功放上电都按表写增益，所以只要在第一次上电（第一次播放）之前改好表就够。
 * 功放驱动（AppleMAX98721Amp）不一定比音频设备先注册，Speaker 的 init 末尾多半还找不到它，因此在下面几处都试：
 *   - refract_spk_init / refract_spk_publish：设备初始化、每次重发布控件；
 *   - refract_streams：设备发布、重发布流（设备启动时；HAL 改格式开流前也会重发布）；
 *   - refract_spk_set：HAL 给 Speaker 设任何控件（coreaudiod 发现设备后先恢复存档的音量/静音，早于应用播放）。
 * 前三处都在 HAL 能看到设备之前或配置流程里，只改表、不写寄存器（同原来 init 里的做法：那时 I2C/上电状态不明）；
 * setControlValue 里本来就会调 AMP_APPLY_GAIN，apply 为真且表真的改了才立即按表重写寄存器（万一已经在放）。
 * 没有一处能保证一定早于第一次上电：严格的保证要在功放自己的上电/写增益路径上挂钩（AMP_APPLY_GAIN 入口），
 * 那需要新的挂钩点（audio_controls.py/.S），这里没有做。
 */
static void clamp_gain(int apply)
{
	void *amp = find_amp();
	uint32_t count = 0, i, lowered = 0;
	uint8_t *table;

	if (amp == 0) {
		return;
	}
	table = gain_table(amp, &count);
	for (i = 0; table != 0 && i < count; i++) {
		if (table[1 + 0x10 * i] > GAIN_MAX) {
			table[1 + 0x10 * i] = GAIN_MAX;
			lowered = 1;
		}
	}
	if (apply && lowered) {
		AMP_APPLY_GAIN(amp);
	}
	ZNK8OSObject7releaseEv(amp);
}

static void put(void *dict, const char *key, uint64_t value, uint32_t bits)
{
	void *number = ZN8OSNumber10withNumberEyj(value, bits);

	if (number != 0) {
		ZN12OSDictionary9setObjectEPKcPK15OSMetaClassBase(dict, key, number);
		ZNK8OSObject7releaseEv(number);
	}
}

/* 控件的 range map 换成单段：start_db 起、每档 db_step（都是 dB），整数值 start_int..start_int+steps */
static void set_range(void *control, int64_t start_db, uint64_t db_step_q32, uint32_t start_int, uint32_t steps)
{
	void *range = ZN12OSDictionary12withCapacityEj(4);
	void *ranges = ZN7OSArray12withCapacityEj(1);

	if (range && ranges) {
		put(range, "start db value", (uint64_t)(start_db << 32), 64);
		put(range, "start int value", start_int, 32);
		put(range, "db per step", db_step_q32, 64);
		put(range, "integer steps", steps, 32);
		ZN7OSArray9setObjectEPK15OSMetaClassBase(ranges, range);
		ZN12OSDictionary9setObjectEPKcPK15OSMetaClassBase(control, "range map", ranges);
	}
	if (ranges) {
		ZNK8OSObject7releaseEv(ranges);
	}
	if (range) {
		ZNK8OSObject7releaseEv(range);
	}
}

static int uid_is(void *device, const char *name)
{
	void *uid = ZNK15IORegistryEntry11getPropertyEPKc(device, "device UID");

	uid = (void *)ZN15OSMetaClassBase12safeMetaCastEPKS_PK11OSMetaClass(uid, ZN8OSString10gMetaClassE);
	return uid != 0 && ZNK8OSString9isEqualToEPKc(uid, name);
}

static uint32_t number_of(void *dict, const char *key)
{
	void *n = ZNK12OSDictionary9getObjectEPKc(dict, key);

	n = (void *)ZN15OSMetaClassBase12safeMetaCastEPKS_PK11OSMetaClass(n, ZN8OSNumber10gMetaClassE);
	return n ? ZNK8OSNumber18unsigned32BitValueEv(n) : 0xffffffff;
}

static void *dict_at(void *array, uint32_t i)
{
	return (void *)ZN15OSMetaClassBase12safeMetaCastEPKS_PK11OSMetaClass(
		ZNK7OSArray9getObjectEj(array, i), ZN12OSDictionary10gMetaClassE);
}

static void put_string(void *dict, const char *key, const char *value)
{
	void *string = ZN8OSString11withCStringEPKc(value);

	if (string != 0) {
		ZN12OSDictionary9setObjectEPKcPK15OSMetaClassBase(dict, key, string);
		ZNK8OSObject7releaseEv(string);
	}
}

/*
 * Codec 输入数据源（369）：选项名换成 Mac 的叫法（HAL/声音设置把当前数据源名当输入设备名显示），
 * 只留当前插拔状态对应的那一个（Apple Silicon Mac：内置麦克风 / 插耳机才有外置麦克风）：声音设置把多个源
 * 各列一行却都显示当前源的名字；副麦克风（降噪用）、"Disabled" 不露。驱动实际选的源由 select_source 跟着切。
 */
static uint32_t jack_state(void *controls);

static void rename_sources(void *control, uint32_t jack)
{
	uint32_t keep = jack == 1 ? FOURCC('e', 'm', 'i', 'c') : FOURCC('i', 'm', 'i', 'c');
	void *items = (void *)ZN15OSMetaClassBase12safeMetaCastEPKS_PK11OSMetaClass(
		ZNK12OSDictionary9getObjectEPKc(control, "selectors"), ZN7OSArray10gMetaClassE);
	uint32_t i = items ? ZNK7OSArray8getCountEv(items) : 0;

	while (i-- > 0) {
		void *item = dict_at(items, i);
		uint32_t value = item ? number_of(item, "value") : 0xffffffff;

		if (value != keep) {
			ZN7OSArray12removeObjectEj(items, i);
		} else if (value == FOURCC('e', 'm', 'i', 'c')) {
			put_string(item, "name", "外置麦克风");
		} else if (value == FOURCC('i', 'm', 'i', 'c')) {
			put_string(item, "name", "iPad麦克风");
		}
	}
}

/* Speaker 的输入是功放的电流/电压检测回采（扬声器保护用），不是麦克风：去掉输入侧控件 */
static void fix_speaker(void *controls)
{
	uint32_t i = ZNK7OSArray8getCountEv(controls);

	while (i-- > 0) {
		void *control = dict_at(controls, i);

		if (control && number_of(control, "scope") == FOURCC('i', 'n', 'p', 't')) {
			ZN7OSArray12removeObjectEj(controls, i);
		}
	}
}

/*
 * Codec（CS42L81 耳机口）输出控件：305 主音量、308 元素 2 音量的 range map 全 0（0 档、0 dB/档），
 * HAL 换算出 NaN；元素 1 的 306（-162..+24 dB，0.5 dB 一档）和 307 静音才是耳机通路实际在用的。
 * 删掉两个空音量，306/307 挪到元素 0（主），macOS 的滑块/音量键/静音只认主元素或左右声道成对的控件；
 * 306 的范围收窄到耳机实用段。
 */
static void fix_codec(void *controls)
{
	uint32_t i = ZNK7OSArray8getCountEv(controls);

	while (i-- > 0) {
		void *control = dict_at(controls, i);
		uint32_t id = control ? number_of(control, "control ID") : 0;

		if (id == 305 || id == 308) {
			ZN7OSArray12removeObjectEj(controls, i);
		} else if (id == 306 || id == 307) {
			put(control, "element", 0, 32);
		}
		if (id == 306) {
			/* 驱动整数值 0 = -162 dB、0.5 dB 一档到 +24 dB；HAL 按 dB 线性给滑块，整段太宽，
			 * 只露 -60..0 dB（整数 204..324），驱动收到的仍是它自己的整数值 */
			set_range(control, -60, 1ULL << 31, 204, 120);
		}
		if (id == 369) {
			rename_sources(control, jack_state(controls) == 1);
		}
	}
}

/*
 * 喇叭音量：只给元素 1/2 左右声道（跟 Mac 内置扬声器一样；再加元素 0 主音量 HAL 就不给虚拟平衡、
 * 声音设置显示"没有输出控制"），主音量/音量键走 HAL 的虚拟主音量。功放表第 i 项对应声道 i+1。
 */
#define ATTEN(packed, e) (((packed) >> (8 * (e))) & 0xff)

/* 各控件相对上限的衰减，每个一字节打包存在设备属性里（本模块没有可写数据区；没有属性 = 全 0 = 上限） */
static uint32_t atten_of(void *device)
{
	void *n = (void *)ZN15OSMetaClassBase12safeMetaCastEPKS_PK11OSMetaClass(
		ZNK15IORegistryEntry11getPropertyEPKc(device, "refract atten"), ZN8OSNumber10gMetaClassE);

	return n ? ZNK8OSNumber18unsigned32BitValueEv(n) : 0;
}

/* 给 Speaker 设备的控件数组追加音量控件 */
static void add_control(void *device, void *controls)
{
	void *control;
	uint32_t e, atten;

	/* init 时功放驱动多半还没注册，不查功放；初值报上限（增益表由 clamp_gain 压到上限），HAL 随后会按存档值设一次 */
	if (controls == 0 || !uid_is(device, "Speaker")) {
		return;
	}
	atten = atten_of(device);
	for (e = 1; e < 3; e++) {
		control = ZN12OSDictionary12withCapacityEj(12);
		if (control == 0) {
			return;
		}
		/* 1 dB 一档；dB 值只用于显示与刻度，按 98925/6 系列 -6 dB 起算 */
		set_range(control, GAIN_MIN - 7, 1ULL << 32, GAIN_MIN, GAIN_MAX - GAIN_MIN);
		put(control, "control ID", SPK_CONTROL_ID + e, 32);
		put(control, "variant", 0, 32);
		put(control, "scope", FOURCC('o', 'u', 't', 'p'), 32);
		put(control, "element", e, 32);
		put(control, "class", FOURCC('v', 'l', 'm', 'e'), 32);
		put(control, "base class", FOURCC('l', 'e', 'v', 'l'), 32);
		put(control, "value", GAIN_MAX - ATTEN(atten, e), 32);
		put(control, "transfer function", 0, 32);
		put(control, "read only", 0, 32);
		ZN7OSArray9setObjectEPK15OSMetaClassBase(controls, control);
		ZNK8OSObject7releaseEv(control);
	}
}

/*
 * 耳机自动切换（Apple Silicon Mac 的做法：耳机设备插上才出现）：Codec 没插耳机时 "output streams" 发空数组，
 * HAL 就不把它当输出设备，默认输出落回喇叭；插上恢复，HAL 按记住的偏好切回耳机。麦克风在同一设备的输入侧，不受影响。
 * 插拔状态取 Codec 的输出 jack 控件（300）值，驱动检测到插拔会改值并重发布控件；记在设备属性 "refract jack"。
 * 原数组暂存在 "refract output streams"。
 */
#define JACK_CONTROL_ID 300
#define JACK_UNKNOWN 0xffffffff

static void *find_control(void *controls, uint32_t id)
{
	uint32_t i = ZNK7OSArray8getCountEv(controls);

	while (i-- > 0) {
		void *control = dict_at(controls, i);

		if (control && number_of(control, "control ID") == id) {
			return control;
		}
	}
	return 0;
}

static uint32_t jack_state(void *controls)
{
	void *control = find_control(controls, JACK_CONTROL_ID);

	return control ? number_of(control, "value") != 0 : JACK_UNKNOWN;
}

/*
 * 输入数据源（369）开机是空的（iOS 由 mediaserverd 选路，macOS 没人选），codec 不接任何麦克风。
 * 跟 Mac 一样随插拔切：插耳机用耳机麦克风，拔了用机身麦克风。手动选的源保持到下次插拔。
 * 开机那次在驱动起来后 HAL 第一次设 Codec 控件时选（refract_spk_set），插拔时在 refract_jack 里切。
 */
#define SOURCE_CONTROL_ID 369

static void select_source(void *device, uint32_t jack)
{
	uint32_t in[2] = { SOURCE_CONTROL_ID, jack == 1 ? FOURCC('e', 'm', 'i', 'c') : FOURCC('i', 'm', 'i', 'c') };
	uint64_t none = 0;

	SET_CONTROL_VALUES(device, in, 0, sizeof(in), &none);
}

static uint32_t saved_jack(void *device)
{
	void *n = ZNK15IORegistryEntry11getPropertyEPKc(device, "refract jack");

	n = (void *)ZN15OSMetaClassBase12safeMetaCastEPKS_PK11OSMetaClass(n, ZN8OSNumber10gMetaClassE);
	return n ? ZNK8OSNumber18unsigned32BitValueEv(n) : JACK_UNKNOWN;
}

static void *array_property(void *device, const char *key)
{
	return (void *)ZN15OSMetaClassBase12safeMetaCastEPKS_PK11OSMetaClass(
		ZNK15IORegistryEntry11getPropertyEPKc(device, key), ZN7OSArray10gMetaClassE);
}

/* 没插耳机时这台设备只剩内置麦克风，名字跟着换（HAL 在配置变更后重读设备名） */
static void codec_name(void *device, uint32_t jack)
{
	ZN15IORegistryEntry11setPropertyEPKcS1_(device, "device name", jack == 1 ? "外置耳机" : "iPad麦克风");
}

static void apply_outputs(void *device, uint32_t jack)
{
	codec_name(device, jack);
	if (jack == 0) {
		void *outputs = array_property(device, "output streams");

		if (outputs != 0 && ZNK7OSArray8getCountEv(outputs) != 0) {
			void *none = ZN7OSArray12withCapacityEj(1);

			if (none != 0) {
				ZN15IORegistryEntry11setPropertyEPKcP8OSObject(device, "refract output streams", outputs);
				ZN15IORegistryEntry11setPropertyEPKcP8OSObject(device, "output streams", none);
				ZNK8OSObject7releaseEv(none);
			}
		}
	} else if (jack == 1) {
		void *saved = array_property(device, "refract output streams");

		if (saved != 0) {
			ZN15IORegistryEntry11setPropertyEPKcP8OSObject(device, "output streams", saved);
			ZN15IORegistryEntry14removePropertyEPKc(device, "refract output streams");
		}
	}
}

/* 控件发布时记下开机的插拔状态（之后的插拔驱动不重发布控件，见 refract_jack） */
static void track_jack(void *device, void *controls)
{
	uint32_t jack = jack_state(controls), prev = saved_jack(device);

	if (jack == JACK_UNKNOWN || prev != JACK_UNKNOWN) {
		return;
	}
	ZN15IORegistryEntry11setPropertyEPKcyj(device, "refract jack", jack, 32);
	if (array_property(device, "output streams") != 0 || array_property(device, "refract output streams") != 0) {
		apply_outputs(device, jack);
		REQUEST_CONFIG_CHANGE(device, FOURCC('r', 'f', 'j', 'k'), 0, 0, 0);
	}
}

/*
 * 插拔：驱动原地改 jack 控件（300/301）的值、随后通知 HAL，不走 publishControls。在通知之前比对状态，变了就
 * 换输出流、切输入源、调驱动的 publishControls 重发布控件（refract_spk_publish 按新状态只留对应的输入源），
 * 再请 HAL 做一次配置变更（驱动不认识的类型，基类直接成功），HAL 随即重读流和控件。
 */
void refract_jack(void *device)
{
	void *controls = array_property(device, "controls");
	uint32_t jack = controls ? jack_state(controls) : JACK_UNKNOWN;

	if (!uid_is(device, "Codec") || jack == JACK_UNKNOWN || jack == saved_jack(device)) {
		return;
	}
	ZN15IORegistryEntry11setPropertyEPKcyj(device, "refract jack", jack, 32);
	apply_outputs(device, jack);
	select_source(device, jack);
	PUBLISH_CONTROLS(device, 0);
	REQUEST_CONFIG_CHANGE(device, FOURCC('r', 'f', 'j', 'k'), 0, 0, 0);
}

/* publishControls 中点：x0 = 设备，x1 = 即将 setProperty("controls") 的 OSArray。
 * init 里的首次发布早于 device UID，认不出；之后控件变化重发布时走这里。 */
void refract_spk_publish(void *device, void *controls)
{
	if (controls != 0 && uid_is(device, "Codec")) {
		fix_codec(controls);
		track_jack(device, controls);
	}
	if (controls != 0 && uid_is(device, "Speaker")) {
		fix_speaker(controls);
		clamp_gain(0);
	}
	add_control(device, controls);
}

/* init 末尾（device UID 已设）：往已发布的 "controls" 数组里追加 */
void refract_spk_init(void *device)
{
	void *controls = ZNK15IORegistryEntry11getPropertyEPKc(device, "controls");

	refract_spk_publish(device, (void *)ZN15OSMetaClassBase12safeMetaCastEPKS_PK11OSMetaClass(controls, ZN7OSArray10gMetaClassE));
	/* 设备名换成 Mac 的叫法（原来是 "Codec"/"Speaker"） */
	if (uid_is(device, "Speaker")) {
		clamp_gain(0);                 /* 多半还找不到功放（见 clamp_gain），后面的钩子会再试 */
		ZN15IORegistryEntry11setPropertyEPKcS1_(device, "device name", "iPad扬声器");
	} else if (uid_is(device, "Codec")) {
		codec_name(device, saved_jack(device));
	}
}

/*
 * IOAudio2Device 发布流（两处 setProperty("input streams", 数组) 之前，"output streams" 已设好）：Speaker 的输入流是功放 I/V 回采，
 * 发空数组，HAL 就不把它当输入设备（不进输入列表、不抢默认输入）。数组是这次发布现建的字典表，清空不影响驱动。
 */
void refract_streams(void *device, void *inputs)
{
	if (uid_is(device, "Speaker")) {
		if (inputs != 0) {
			ZN7OSArray15flushCollectionEv(inputs);
		}
		clamp_gain(0);
	}
	/* 刚发布的输出流：没插耳机就照样藏起来 */
	if (uid_is(device, "Codec") && saved_jack(device) == 0) {
		apply_outputs(device, 0);
	}
}

/* AppleEmbeddedAudioDevice::setControlValue(this, controlID, value, *outValue) */
uint64_t refract_spk_set(void *device, uint32_t id, uint32_t value, uint32_t *out)
{
	void *amp;
	uint32_t count, i, atten, shift;
	uint8_t *table;

	/* 驱动起来后 HAL 第一次给 Codec 设控件（恢复音量等）时补选开机输入源 */
	if (uid_is(device, "Codec") && ZNK15IORegistryEntry11getPropertyEPKc(device, "refract source") == 0) {
		ZN15IORegistryEntry11setPropertyEPKcyj(device, "refract source", 1, 32);
		select_source(device, saved_jack(device));
	}
	if (id - SPK_CONTROL_ID > 2) {
		/* Speaker 的其他控件（静音等）：HAL 发现设备后恢复设置就走这里，趁机把增益表压到上限 */
		if (uid_is(device, "Speaker")) {
			clamp_gain(1);
		}
		return PASS;
	}
	if (value < GAIN_MIN) {
		value = GAIN_MIN;
	}
	if (value > GAIN_MAX) {
		value = GAIN_MAX;
	}
	amp = find_amp();
	if (amp == 0) {
		return RET(0xE00002C0);        /* kIOReturnNoDevice */
	}
	shift = 8 * (id - SPK_CONTROL_ID);
	atten = (atten_of(device) & ~(0xffu << shift)) | ((GAIN_MAX - value) << shift);
	ZN15IORegistryEntry11setPropertyEPKcyj(device, "refract atten", atten, 32);
	table = gain_table(amp, &count);
	for (i = 0; i < count; i++) {
		int gain = GAIN_MAX - ATTEN(atten, i < 2 ? i + 1 : 0);

		table[1 + 0x10 * i] = (uint8_t)(gain < GAIN_MIN ? GAIN_MIN : gain);
	}
	AMP_APPLY_GAIN(amp);
	ZNK8OSObject7releaseEv(amp);
	if (out != 0) {
		*out = value;
	}
	return RET(kIOReturnSuccess);
}
/*
 * 音量键：AppleM68Buttons 的 DeviceUsagePairs 只有 Telephony（11/1），macOS 的按键翻译（NX 系统键：音量、电源）
 * 只接手声明了键盘/消费者控制的服务，按键事件（0x0C/0xE9、0xEA）到了 HID 事件系统也没人转。
 * IOHIDEventService::start 写 DeviceUsagePairs 属性前补一对消费者控制（0x0C/1），跟 Mac 的媒体键设备一样。
 * 数组是服务自己缓存的（还没发布）。
 */
void *refract_usage_pairs(void *service, void *pairs)
{
	void *cls = ZNK15IORegistryEntry11getPropertyEPKc(service, "IOClass");
	void *pair;

	if (pairs == 0 || cls == 0 || !ZNK8OSString9isEqualToEPKc(cls, "AppleM68Buttons") || ZNK7OSArray8getCountEv(pairs) != 1) {
		return pairs;
	}
	pair = ZN12OSDictionary12withCapacityEj(2);
	if (pair != 0) {
		put(pair, "DeviceUsagePage", 0x0c, 32);
		put(pair, "DeviceUsage", 1, 32);
		ZN7OSArray9setObjectEPK15OSMetaClassBase(pairs, pair);
		ZNK8OSObject7releaseEv(pair);
	}
	return pairs;
}

#pragma clang attribute pop
