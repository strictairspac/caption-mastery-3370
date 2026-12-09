"""当周校读票据合成分与学员选拔的纯领域规则。

设计要点（与业务交接一一对应）：

* 每张票据是一次独立复核，先按本行 checks/errors 独立算分；
* 周分是各票据分的等权平均，长票据不会压掉短票据的分量；
* 周分只覆盖有效票据（approved、未撤票、学员/周/量表版匹配）；
* 同一批次回读时，各票据项数、错项之和必须与批次自报总数一致，
  同一批拆成几张也固定可核对。

发布代次不可变，因此票据只在入库代次解析一次（build_index），查询路径
不再重复做字符串校验，6000 张票据的并发查询只做算术聚合。
"""

from collections import defaultdict

from .mastery import bounded


def ticket_score(checks, errors):
    """单张票据按本行项数独立算分，四舍五入，与 check_score 同口径但不限定行数。"""
    return (100 * (checks - errors) + checks // 2) // checks


# 票据、批次和学员编号允许中文等非空白字符，但拒绝控制字符和过短/过长文本。
def _identifier(value, label):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80:
        raise ValueError(f'{label}编号无效')
    if any(ord(ch) < 33 or ch.isspace() for ch in value):
        raise ValueError(f'{label}编号无效')
    return value


def _ticket(raw):
    if not isinstance(raw, dict):
        raise ValueError('校读票据须为对象')
    ticket_id = _identifier(raw.get('id'), '校读票据')
    learner = _identifier(raw.get('learner'), '学员')
    batch = _identifier(raw.get('batch'), '批次')
    week = bounded(raw.get('week'), '周次', 1, 10_000_000)
    checks = bounded(raw.get('checks'), '回读项数', 1, 1_000_000)
    errors = bounded(raw.get('errors'), '错项数', 0, checks)
    status = raw.get('status', 'approved')
    if status not in {'approved', 'voided'}:
        raise ValueError('票据状态须为 approved 或 voided')
    rubric = raw.get('rubric_revision')
    if rubric is not None and not isinstance(rubric, str):
        raise ValueError('量表版号须为文本')
    skill = raw.get('skill')
    if skill is not None and not isinstance(skill, str):
        raise ValueError('技能须为文本')
    return {'id': ticket_id, 'learner': learner, 'batch': batch, 'week': week,
            'checks': checks, 'errors': errors, 'status': status,
            'rubric_revision': rubric, 'skill': skill,
            'score': ticket_score(checks, errors)}


def parse_tickets(raw_tickets):
    """代次入库时调用一次：解析并冻结全部票据。"""
    return tuple(_ticket(item) for item in raw_tickets)


def build_index(raw_tickets):
    """解析票据并按周建立索引，查询路径不再触碰原始字典。"""
    parsed = parse_tickets(raw_tickets)
    by_week = defaultdict(list)
    for ticket in parsed:
        by_week[ticket['week']].append(ticket)
    return {'parsed': parsed, 'by_week': dict(by_week)}


def _batch(raw):
    if not isinstance(raw, dict):
        raise ValueError('批次回读须为对象')
    return {'id': _identifier(raw.get('id'), '批次'),
            'checks': bounded(raw.get('checks'), '批次回读项数', 1, 10_000_000),
            'errors': bounded(raw.get('errors'), '批次回读错项', 0, raw.get('checks')),
            'tickets': bounded(raw.get('tickets'), '批次票据张数', 1, 1_000_000)}


def reconcile_batches(tickets, batches):
    """核对批次回读：同一批拆几张，项数、错项、张数三数一致。

    任一对不上就抛 ValueError；全部一致时返回每个批次的核对结果。
    tickets 既接受原始字典，也接受已解析票据（缓存路径）。
    """
    parsed_tickets = tickets if tickets and all('score' in item for item in tickets) \
        else parse_tickets(tickets)
    parsed_batches = {item['id']: item for item in (_batch(value) for value in batches)}
    sums = {}
    for ticket in parsed_tickets:
        aggregate = sums.setdefault(ticket['batch'], {'checks': 0, 'errors': 0, 'tickets': 0})
        aggregate['checks'] += ticket['checks']
        aggregate['errors'] += ticket['errors']
        aggregate['tickets'] += 1
    unknown = sorted(set(sums) - set(parsed_batches))
    if unknown:
        raise ValueError(f"批次缺少回读总数：{', '.join(unknown)}")
    orphan = sorted(set(parsed_batches) - set(sums))
    if orphan:
        raise ValueError(f"回读批次没有任何票据：{', '.join(orphan)}")
    report = {}
    field_labels = {'checks': '回读项数', 'errors': '错项数', 'tickets': '票据张数'}
    for batch_id, claimed in parsed_batches.items():
        observed = sums[batch_id]
        for field in ('checks', 'errors', 'tickets'):
            if claimed[field] != observed[field]:
                raise ValueError(
                    f'批次 {batch_id} 的{field_labels[field]}不一致：自报 {claimed[field]}，实拆 {observed[field]}')
        report[batch_id] = {'id': batch_id, **observed, 'consistent': True}
    return report


def _mean(scores):
    # 与 check_score 一致的四舍五入口径：(总和 + n//2)//n，避免浮点误差。
    return (sum(scores) + len(scores) // 2) // len(scores)


def _filter_approved(tickets, learner, week, rubric_revision, skill):
    result = []
    for ticket in tickets:
        if (ticket['status'] != 'approved' or ticket['learner'] != learner or
                ticket['week'] != week):
            continue
        if rubric_revision is not None and ticket['rubric_revision'] != rubric_revision:
            continue
        if skill is not None and ticket['skill'] != skill:
            continue
        result.append(ticket)
    return result


def valid_tickets(tickets, learner, week, rubric_revision=None, skill=None):
    """只保留当周覆盖该学员的有效票据（接受原始字典）。"""
    parsed = tickets if tickets and all('score' in item for item in tickets) else parse_tickets(tickets)
    return _filter_approved(parsed, learner, week, rubric_revision, skill)


def summarize_index(index, learner, week, rubric_revision=None, skill=None):
    """基于预建索引合成一名学员当周的掌握分，查询路径零解析。"""
    effective = _filter_approved(index['by_week'].get(week, ()), learner, week, rubric_revision, skill)
    if not effective:
        raise ValueError('该学员当周没有有效校读票据')
    batches = {}
    for ticket in effective:
        aggregate = batches.setdefault(ticket['batch'], {'id': ticket['batch'], 'checks': 0,
                                                         'errors': 0, 'tickets': 0})
        aggregate['checks'] += ticket['checks']
        aggregate['errors'] += ticket['errors']
        aggregate['tickets'] += 1
    per_ticket = [{'id': item['id'], 'batch': item['batch'], 'checks': item['checks'],
                   'errors': item['errors'], 'score': item['score']} for item in effective]
    # 等权平均：每张票据一票，项数多的长票据不占更大权重。
    weekly_score = _mean([item['score'] for item in effective])
    return {'learner': learner, 'week': week, 'weekly_score': weekly_score,
            'ticket_count': len(effective),
            'total_checks': sum(item['checks'] for item in effective),
            'total_errors': sum(item['errors'] for item in effective),
            'batches': sorted(batches.values(), key=lambda item: item['id']),
            'tickets': sorted(per_ticket, key=lambda item: item['id'])}


def summarize_week(tickets, learner, week, rubric_revision=None, skill=None):
    """原始字典入口：解析后走与索引相同的聚合逻辑。"""
    return summarize_index(build_index(tickets), learner, week, rubric_revision, skill)


def select_index(index, week, cutoff=86, rubric_revision=None, skill=None):
    """基于预建索引按当周掌握分定人选，cutoff 分以下不入选。"""
    bounded(cutoff, '入选分数线', 0, 100)
    week_tickets = index['by_week'].get(week, ())
    learners = sorted({item['learner'] for item in week_tickets if item['status'] == 'approved'})
    selected, roster = [], []
    for learner in learners:
        summary = summarize_index(index, learner, week, rubric_revision, skill)
        chosen = summary['weekly_score'] >= cutoff
        roster.append({'learner': learner, 'weekly_score': summary['weekly_score'],
                       'ticket_count': summary['ticket_count'], 'selected': chosen})
        if chosen:
            selected.append(learner)
    return {'week': week, 'cutoff': cutoff, 'selected': selected, 'roster': roster}


def select_learners(tickets, week, cutoff=86, rubric_revision=None, skill=None):
    """原始字典入口。"""
    return select_index(build_index(tickets), week, cutoff, rubric_revision, skill)
