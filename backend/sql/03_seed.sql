-- =====================================================================
--  导入收尾 / 批次回滚 过程，以及字典、角色等种子数据
-- =====================================================================

-- 导入收尾：刷新轨迹段 → 重建航次 → 判定异常事件 → 更新统计信息
CREATE OR REPLACE FUNCTION finalize_import(p_from timestamptz, p_to timestamptz) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE s int; v int; e int;
BEGIN
    s := refresh_track_segment((p_from AT TIME ZONE 'Asia/Shanghai')::date, (p_to AT TIME ZONE 'Asia/Shanghai')::date);
    v := rebuild_voyages();
    e := detect_events(p_from - interval '1 day', p_to + interval '1 day');
    ANALYZE trajectory_point;
    ANALYZE track_segment;
    RETURN jsonb_build_object('segments', s, 'voyages', v, 'events', e);
END $$;

-- 整批回滚：删除该批次的轨迹点，并重建受影响的派生数据
CREATE OR REPLACE FUNCTION rollback_batch(p_batch int) RETURNS int
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE b import_batch; n int;
BEGIN
    SELECT * INTO b FROM import_batch WHERE batch_id = p_batch FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION '批次 % 不存在', p_batch; END IF;
    IF b.status <> 'DONE' THEN RAISE EXCEPTION '批次 % 当前状态为 %，不可回滚', p_batch, b.status; END IF;
    DELETE FROM trajectory_point WHERE batch_id = p_batch;
    GET DIAGNOSTICS n = ROW_COUNT;
    IF b.time_min IS NOT NULL THEN
        DELETE FROM alarm_event
         WHERE status = 'OPEN' AND start_time >= b.time_min - interval '1 day' AND start_time <= b.time_max;
        PERFORM finalize_import(b.time_min, b.time_max);
    END IF;
    UPDATE import_batch SET status = 'ROLLED_BACK', message = format('已回滚，删除 %s 个轨迹点', n) WHERE batch_id = p_batch;
    RETURN n;
END $$;

-- ---------------------------------------------------------------------
INSERT INTO vessel_type VALUES
    (30, '渔船', 'FISHING'), (31, '拖带船', 'TUG'), (36, '帆船', 'OTHER'), (37, '游艇', 'OTHER'),
    (50, '引航船', 'OTHER'), (51, '搜救船', 'OTHER'), (52, '拖轮', 'TUG'), (55, '执法船', 'OTHER'),
    (60, '客船', 'PASSENGER'), (70, '货船', 'CARGO'), (80, '油轮', 'TANKER'), (90, '其他', 'OTHER');

INSERT INTO country VALUES
    ('CN', '中国', 'China', '{412,413,414}'), ('HK', '中国香港', 'Hong Kong, China', '{477}'),
    ('TW', '中国台湾', 'Taiwan, China', '{416}'), ('KR', '韩国', 'Republic of Korea', '{440,441}'),
    ('JP', '日本', 'Japan', '{431,432}'), ('SG', '新加坡', 'Singapore', '{563,564,565,566}'),
    ('PA', '巴拿马', 'Panama', '{351,352,353,354,355,356,357,370,371,372,373}'),
    ('LR', '利比里亚', 'Liberia', '{636}'), ('MH', '马绍尔群岛', 'Marshall Islands', '{538}');

INSERT INTO nav_status VALUES
    (0, '在航（主机推进）', true), (1, '锚泊', false), (2, '失控', false), (3, '操纵受限', true),
    (4, '吃水受限', true), (5, '系泊', false), (6, '搁浅', false), (7, '从事捕捞', true),
    (8, '在航（帆船）', true), (9, '保留', false), (10, '保留', false), (11, '保留', false),
    (12, '保留', false), (13, '保留', false), (14, 'AIS-SART', false), (15, '未定义', false);

INSERT INTO event_type VALUES
    ('OVERSPEED', '超速', 2, '在限速区内航速超过该区限速', '{"tolerance": 1.05}'),
    ('ABNORMAL_STOP', '异常停留', 2, '在港口范围以外长时间低速停留', '{"min_hours": 4, "max_sog": 0.5}'),
    ('SIGNAL_LOSS', '信号缺失', 2, '在航状态下 AIS 报文长时间中断', '{"min_gap_min": 60}');

INSERT INTO user_role (role_code, role_name, description, all_areas, can_import, can_manage, can_audit) VALUES
    ('ADMIN',   '系统管理员',   '全部数据与功能：导入、资料维护、审计', true,  true,  true,  true),
    ('MSA',     '海事监管人员', '辖区内船舶动态监管与异常事件处置',     false, false, true,  false),
    ('PORT',    '港口管理人员', '所辖港区水域的到离港与在港船舶',       false, false, false, false),
    ('ANALYST', '航运分析人员', '全域历史轨迹的只读查询与分析',         true,  false, false, false);
