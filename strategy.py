"""Событийная long-only стратегия, исследовательский вариант PipelineGuard. На учебных днях количественные новости
часто предшествуют движению котировок на 5–10 секунд. Извлекаем разницу
факта и прогноза, учитываем экономический знак метрики и принадлежность
показателя компании или конкуренту. При положительном сигнале набираем
позицию короткими IOC-заявками, затем выходим; отрицательный сигнал
прекращает покупки. Ценовой допуск ограничен, учитываем комиссию каждого
лота, доступные деньги, позиции, границы цен и команды в пути.
Для задержанных IOC консервативно резервируем деньги по лимиту и акции
до исполнения, не учитывая ожидаемую выручку от продажи. Не торгуем
если прогнозируемая выручка по линейной модели не покрывает текущую
стоимость покупки по глубине стакана и обе комиссии. Не торгуем
без распознаваемого сигнала: исследованные простые трендовые правила не
покрывали издержки. Пример train-01/context, шаг 2095, S06: ждали 57%
отменённых заказов, факт 35%, сюрприз +22 п.п., прогноз +101.08 б.п.
Наблюдавшееся движение midpoint за 15 секунд +119.67 б.п.; условная
сделка одной акции (ask t+1, bid t+16) после комиссий +108.55 б.п.
Это не результат исполнения собственной заявки. Исторический replay
не воспроизводит наш market impact.
"""
import re

_POS = ('продлённых договоров','повторных заказов','заявок без доработки','оплат в срок')
_NEG = ('отменённых заказов','заявок с доработкой','просроченных оплат','расторгнутых договоров')
_W, _H, _TOL = 8, 20, 3


def parse_news(text):
    m = re.search(r'(Смотрим на [^.]+|Ниже — цифры [^.]+|Взяли данные [^.]+)\.\s*(.*)', text.lower(), re.I)
    if not m:
        return None
    subject, tail = m[1].lower(), m[2].lower()
    nums = [int(x) for x in re.findall(r'(\d+)%', tail)]
    metric = next((x for x in _POS + _NEG if x in tail), None)
    if metric is None or len(nums) != 2:
        return None
    forecast_first = any(x in tail[:tail.index('%')] for x in ('прогноз','ждали','в план'))
    pred, fact = nums if forecast_first else nums[::-1]
    rival = any(x in subject for x in ('соседней','конкурент','конкурирующ'))
    return (fact-pred)*(1 if metric in _POS else -1)*(-1 if rival else 1)


def init(meta):
    instruments = meta['instruments']
    symbols = sorted(instruments)
    return {'symbols':symbols, 'tick':{s:instruments[s]['tick_size_kopecks'] for s in symbols},
            'sector':{s:instruments[s]['sector'] for s in symbols},
            'mark2':{s:2*instruments[s]['open_ticks']*instruments[s]['tick_size_kopecks'] for s in symbols},
            'duration':meta['duration_s'], 'fee':meta['fee_bps'], 'max_order':meta['max_order'],
            'max_position':meta['max_position'], 'end':dict.fromkeys(symbols,-1),
            'exit':dict.fromkeys(symbols,0), 'signal':dict.fromkeys(symbols,0),
            'ref':{s:2*instruments[s]['open_ticks']*instruments[s]['tick_size_kopecks'] for s in symbols}}


def _limit(obs, s, px, buy):
    low, high = obs['price_bands'][s]
    raw = (px*(10000+8)+9999)//10000 if buy else px*(10000-3)//10000
    limit = min(high, max(low, raw))
    if (buy and limit < px) or (not buy and limit > px) or limit <= 0:
        return None
    return limit


def _place(s, side, q, lim):
    return {'type':'PLACE','symbol':s,'side':side,'qty_lots':int(q),'price_ticks':int(lim),'tif':'IOC'}


def act(obs, state):
    t = obs['step']; duration = state['duration']; symbols = state['symbols']; books = obs['books']
    p = obs['portfolio']; pos = p['positions']; skip = {'type':'NOOP'}
    prev = state['mark2'].copy()
    for s in symbols:
        b = books[s]
        if b['bids'] and b['asks']:
            state['mark2'][s] = (b['bids'][0][0]+b['asks'][0][0])*state['tick'][s]
    for item in obs['news']:
        signal = parse_news(item['text'])
        if signal is None or signal == 0:
            continue
        names = item['mentioned_symbols']; groups = item['mentioned_sectors']
        if names:
            targets = names[:1]
        else:
            targets = [s for s in symbols if state['sector'][s] in groups]
            if not targets and '#IKNM' in item['text'].splitlines()[-1]:
                targets = symbols
        for s in targets:
            if s not in state['end']:
                continue
            if signal > 0 and t+_H+1 < duration:
                state['ref'][s] = prev[s]; state['signal'][s] = signal; state['end'][s] = t+_W; state['exit'][s] = t+_H
            elif signal < 0:
                state['signal'][s] = 0; state['end'][s] = -1; state['exit'][s] = t
    if t+1 >= duration:
        return skip,state
    # Commands in transit reserve neither cash nor inventory at the exchange.
    # Reserve worst-case locally, without crediting expected sale proceeds.
    inflight = [x['command'] for x in obs['pending'] if x['command']['type'] != 'NOOP']
    if inflight:
        if obs['open_orders'] or any(c['type']!='PLACE' or c['tif']!='IOC' for c in inflight):
            return skip,state
        p = p.copy()
        p['pending_buys'] = p['pending_buys'].copy()
        p['free_positions'] = p['free_positions'].copy()
        for c in inflight:
            a = c['symbol']; q = c['qty_lots']
            if c['side']=='BUY':
                unit = c['price_ticks']*state['tick'][a]
                p['free_cash_kopecks'] -= q*(unit+(unit*state['fee']+9999)//10000)
                p['pending_buys'][a] += q
            else:
                p['free_positions'][a] -= q
        p['free_cash_kopecks'] = max(0,p['free_cash_kopecks'])
    # No DAY orders created. Defensive cleanup if an open order is observed.
    if obs['open_orders']:
        return {'type':'CANCEL','order_id':obs['open_orders'][0]['order_id']},state
    exits = [s for s in symbols if p['free_positions'][s]>0 and (t>=state['exit'][s] or t>=duration-25) and books[s]['bids']]
    for s in sorted(exits,key=lambda s:(state['exit'][s],-pos[s],s)):
        px, avail = books[s]['bids'][0]; lim = _limit(obs,s,px,False)
        if lim is not None:
            avail = sum(v for price,v in books[s]['bids'] if price>=lim)
        q = min(state['max_order'],p['free_positions'][s],avail)
        if lim is not None and q>0:
            return _place(s,'SELL',q,lim),state
    if t>=duration-25:
        return skip,state
    entries = [s for s in symbols if t<state['end'][s] and t<state['exit'][s] and pos[s]+p['pending_buys'][s]<state['max_position'] and books[s]['asks']]
    if not entries:
        return skip,state
    eq2 = 2*p['cash_kopecks']+sum(pos[s]*state['mark2'][s] for s in symbols)
    budget = eq2//(2*len(entries))
    best = None; best_score = -1.0
    for s in sorted(entries):
        px, avail = books[s]['asks'][0]; lim = _limit(obs,s,px,True)
        if lim is None:
            continue
        avail = sum(v for price,v in books[s]['asks'] if price<=lim)
        cost = lim*state['tick'][s]; reserve = cost+(cost*state['fee']+9999)//10000
        held = pos[s]+p['pending_buys'][s]
        q = min(state['max_order'],state['max_position']-held,avail,p['free_cash_kopecks']//reserve,max(0,budget//reserve-held))
        if q>0:
            # Estimated remaining gross price movement in rubles per command.
            fair = state['ref'][s] * (1 + 4.5943283*state['signal'][s]/10000) / 2
            left=q; total=0
            for price,volume in books[s]['asks']:
                if price>lim: break
                take=min(left,volume); total+=take*price*state['tick'][s]; left-=take
                if not left: break
            if left: continue
            score = q*fair-total-(q*fair+total)*state['fee']/10000
            if score<=0: continue
            if score > best_score:
                best_score = score; best = _place(s,'BUY',q,lim)
    return (best if best is not None else skip),state
