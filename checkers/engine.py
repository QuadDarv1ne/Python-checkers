"""Поиск лучшего хода: порядок ходов, таблица транспозиций, углубление.

Поиск работает с "полными ходами" (Turn): серия обязательных взятий одной
шашкой считается одним ходом, как в правилах. Это делает оценку корректной
и для турецкого удара.

Ускорения:
- MVV-LVA ordering — взятия сортируются по материалу жертвы и атакующего;
- PVS (Principal Variation Search) — нулевое окно для неглавных ходов;
- таблица транспозиций — повторно встреченные позиции не пересчитываются;
- итеративное углубление — поиск идёт от глубины 1 вверх, поэтому в любой
  момент есть готовый лучший ход (важно для лимита по времени и отмены).
"""
import random
import threading
from dataclasses import dataclass, field as dataclass_field
from math import inf
from time import perf_counter
from typing import Callable, Optional

from checkers import rules as R
from checkers.constants import WHITE_CHECKERS
from checkers.enums import CheckerType, SideType
from checkers.field import Field
from checkers.move import Move

# Ход = последовательность шагов одной шашкой
Turn = tuple

# Границы таблицы транспозиций, чтобы память не росла бесконечно
MAX_TRANSPOSITION_ENTRIES = 200_000

# Конечная "оценка мата": в IEEE-754 -inf + n == -inf, поэтому для различения
# "проиграть быстрее / выиграть быстрее" нужна обычная большая константа
MATE_SCORE = 1_000_000.0

# Флаги записей таблицы транспозиций (значение относительно окна поиска)
EXACT, LOWER_BOUND, UPPER_BOUND = 0, 1, 2

# Материалы фигур для MVV-LVA ordering (сортировка взятий)
_CHECKER_MATERIAL = {
    CheckerType.WHITE_REGULAR: 1,
    CheckerType.BLACK_REGULAR: 1,
    CheckerType.WHITE_QUEEN: 3,
    CheckerType.BLACK_QUEEN: 3,
}


def _material(checker_type: CheckerType) -> int:
    '''Материал шашки для MVV-LVA ordering'''
    return _CHECKER_MATERIAL.get(checker_type, 0)


@dataclass
class SearchResult:
    '''Результат поиска'''

    move: Optional[Move] = None
    turn: Turn = ()
    score: float = 0.0
    depth: int = 0
    nodes: int = 0
    elapsed: float = 0.0
    cancelled: bool = False


# --- Применение хода ---------------------------------------------------------

def apply_turn(field: Field, turn: Turn, rules: R.RuleSet) -> dict:
    '''Выполнить полный ход и вернуть данные для отката'''
    legs = turn
    if not legs:
        raise ValueError('apply_turn: пустой ход')
    first = legs[0]
    start_type = field.type_at(first.from_x, first.from_y)
    side = SideType.WHITE if start_type in WHITE_CHECKERS else SideType.BLACK

    captured = []
    seen = set()
    for leg in legs:
        for point in R.capture_points(field, leg):
            key = (point.x, point.y)
            if key in seen:
                continue
            seen.add(key)
            captured.append((point, field.type_at(point.x, point.y)))
            # Turn — уже завершённая серия взятий, поэтому побитая шашка
            # снимается всегда: между ходами она на доске быть не должна.
            # Отложенный съём (турецкий удар) живёт на уровне game.py
            field.at(point.x, point.y).change_type(CheckerType.NONE)

    last = legs[-1]
    promoted = False
    if not R.is_queen(start_type) and R.promotes(side, last.to_y, field.y_size):
        promoted = True

    field.at(last.to_x, last.to_y).change_type(R.queen_type(side) if promoted else start_type)
    field.at(first.from_x, first.from_y).change_type(CheckerType.NONE)

    return {
        'turn': turn,
        'start_type': start_type,
        'start': (first.from_x, first.from_y),
        'end': (last.to_x, last.to_y),
        'captured': captured,
        'promoted': promoted,
        'side': side,
    }


def undo_turn(field: Field, undo: dict):
    '''Откатить ход, выполненный apply_turn'''
    end_x, end_y = undo['end']
    start_x, start_y = undo['start']
    field.at(end_x, end_y).change_type(CheckerType.NONE)
    field.at(start_x, start_y).change_type(undo['start_type'])
    for point, checker_type in undo['captured']:
        field.at(point.x, point.y).change_type(checker_type)


def apply_move(field: Field, move: Move, rules: R.RuleSet) -> dict:
    '''Совместимость: применить один шаг хода'''
    return apply_turn(field, (move,), rules)


# --- Генерация полных ходов --------------------------------------------------

def _man_capture_turns(field: Field, x: int, y: int, side: SideType,
                       rules: R.RuleSet, captured: set, path: list,
                       offsets: list = None) -> list:
    '''Все продолжения серии взятий простой шашкой (или нелетающей дамки)'''
    enemy = R.enemy_checkers(side)
    if offsets is None:
        offsets = R.MOVE_OFFSETS if rules.men_capture_backward else R.forward_offsets(side)

    continuations = []
    for offset in offsets:
        mid_x, mid_y = x + offset.x, y + offset.y
        to_x, to_y = x + offset.x * 2, y + offset.y * 2
        if not field.is_within(to_x, to_y):
            continue
        if (mid_x, mid_y) in captured:
            continue
        if field.type_at(mid_x, mid_y) not in enemy:
            continue
        if field.type_at(to_x, to_y) != CheckerType.NONE:
            continue

        # Турецкий удар: побитая шашка остаётся на доске, поэтому её нужно
        # временно убрать, иначе она загородит продолжение серии.
        # Типы сохраняем фактические: жертвой может быть и дамка
        mover_type = field.type_at(x, y)
        victim_type = field.type_at(mid_x, mid_y)
        field.at(mid_x, mid_y).change_type(CheckerType.NONE)
        field.at(x, y).change_type(CheckerType.NONE)
        field.at(to_x, to_y).change_type(mover_type)

        promoted = rules.promote_ends_chain and R.promotes(side, to_y, field.y_size)
        if promoted:
            field.at(to_x, to_y).change_type(R.queen_type(side))
            continuations.append(path + [Move(x, y, to_x, to_y)])
        else:
            deeper = _man_capture_turns(field, to_x, to_y, side, rules,
                                        captured | {(mid_x, mid_y)},
                                        path + [Move(x, y, to_x, to_y)], offsets)
            continuations.extend(deeper or [path + [Move(x, y, to_x, to_y)]])

        field.at(to_x, to_y).change_type(CheckerType.NONE)
        field.at(x, y).change_type(mover_type)
        field.at(mid_x, mid_y).change_type(victim_type)

    return continuations


def _queen_capture_turns(field: Field, x: int, y: int, side: SideType,
                         captured: set, path: list) -> list:
    '''Все продолжения серии взятий дамкой-летуном'''
    friendly = R.friendly_checkers(side)
    enemy = R.enemy_checkers(side)

    continuations = []
    for offset in R.MOVE_OFFSETS:
        victim = None
        for shift in range(1, field.size):
            current_x, current_y = x + offset.x * shift, y + offset.y * shift
            if not field.is_within(current_x, current_y):
                break
            checker_type = field.type_at(current_x, current_y)
            if victim is None:
                if checker_type in enemy:
                    if (current_x, current_y) in captured:
                        break
                    victim = (current_x, current_y)
                elif checker_type in friendly:
                    break
                continue

            # Дальше идут только пустые клетки — допустимые приземления
            if checker_type != CheckerType.NONE:
                break

            # Типы сохраняем фактические: жертвой может быть и простая, и дамка
            victim_type = field.type_at(victim[0], victim[1])
            field.at(victim[0], victim[1]).change_type(CheckerType.NONE)
            field.at(x, y).change_type(CheckerType.NONE)
            field.at(current_x, current_y).change_type(friendly[1])

            deeper = _queen_capture_turns(field, current_x, current_y, side,
                                          captured | {victim},
                                          path + [Move(x, y, current_x, current_y)])
            continuations.extend(deeper or [path + [Move(x, y, current_x, current_y)]])

            field.at(current_x, current_y).change_type(CheckerType.NONE)
            field.at(x, y).change_type(friendly[1])
            field.at(victim[0], victim[1]).change_type(victim_type)

    return continuations


def generate_turns(field: Field, side: SideType, rules: R.RuleSet) -> list:
    '''Все допустимые полные ходы стороны'''
    capture_turns = []
    for y in range(field.y_size):
        for x in range(field.x_size):
            checker_type = field.type_at(x, y)
            if checker_type not in R.friendly_checkers(side):
                continue

            if R.is_queen(checker_type):
                if rules.queen_flying:
                    capture_turns.extend(_queen_capture_turns(field, x, y, side, set(), []))
                else:
                    # Нелетающая дамка бьёт во все 4 направления независимо от
                    # того, бьёт ли простая шашка назад (как в rules.required_moves)
                    capture_turns.extend(_man_capture_turns(field, x, y, side, rules, set(), [],
                                                            offsets=R.MOVE_OFFSETS))
            else:
                capture_turns.extend(_man_capture_turns(field, x, y, side, rules, set(), []))

    if rules.queen_must_capture:
        queen_turns = [turn for turn in capture_turns
                       if R.is_queen(field.type_at(turn[0].from_x, turn[0].from_y))]
        if queen_turns:
            return queen_turns

    if capture_turns:
        return capture_turns

    return [(move,) for move in R.optional_moves(field, side, rules)]


def turn_captures(field: Field, turn: Turn) -> int:
    '''Сколько шашек снимает ход'''
    seen = set()
    for leg in turn:
        for point in R.capture_points(field, leg):
            seen.add((point.x, point.y))
    return len(seen)


# --- Оценка позиции ----------------------------------------------------------

def evaluate_field(field: Field, side: SideType) -> float:
    '''Оценка позиции: материал, центр, защита, продвижение, эндшпиль.

    Один проход по доске собирает шашки и материал заодно, позиционная
    часть считается по собранному списку: оценка не делает четыре
    отдельных обхода поля (материал, счётчики, позиции).
    '''
    x_size = field.x_size
    y_size = field.y_size

    pieces = []
    white_regular = white_queen = black_regular = black_queen = 0

    for y in range(y_size):
        for x in range(x_size):
            checker_type = field.type_at(x, y)
            if checker_type == CheckerType.NONE:
                continue

            if checker_type == CheckerType.WHITE_REGULAR:
                white_regular += 1
            elif checker_type == CheckerType.WHITE_QUEEN:
                white_queen += 1
            elif checker_type == CheckerType.BLACK_REGULAR:
                black_regular += 1
            elif checker_type == CheckerType.BLACK_QUEEN:
                black_queen += 1
            pieces.append((x, y, checker_type))

    if side == SideType.WHITE:
        my_score = white_regular + 3 * white_queen
        enemy_score = black_regular + 3 * black_queen
    else:
        my_score = black_regular + 3 * black_queen
        enemy_score = white_regular + 3 * white_queen

    if enemy_score == 0:
        return MATE_SCORE
    if my_score == 0:
        return -MATE_SCORE

    positional = 0.0
    center_x = (x_size - 1) / 2
    center_y = (y_size - 1) / 2
    endgame = len(pieces) <= 4

    for x, y, checker_type in pieces:
        own_side = SideType.WHITE if checker_type in WHITE_CHECKERS else SideType.BLACK

        distance_to_center = abs(x - center_x) + abs(y - center_y)
        center_bonus = (4 - distance_to_center) * 0.1

        defense_bonus = 0.0
        for offset in R.MOVE_OFFSETS:
            if field.is_within(x + offset.x, y + offset.y):
                if field.type_at(x + offset.x, y + offset.y) in R.friendly_checkers(own_side):
                    defense_bonus += 0.2

        # Продвижение считается в направлении самой шашки, поэтому
        # зеркальные позиции оцениваются одинаково
        if checker_type in (CheckerType.WHITE_REGULAR, CheckerType.WHITE_QUEEN):
            advance_bonus = (y_size - 1 - y) * 0.05
            rows_to_promotion = y
        else:
            advance_bonus = y * 0.05
            rows_to_promotion = y_size - 1 - y

        if endgame and not R.is_queen(checker_type):
            # В эндшпиле простая шашка тем ценнее, чем ближе к дамке
            advance_bonus += (y_size - rows_to_promotion) * 0.12

        if endgame and R.is_queen(checker_type):
            # Дамке важна подвижность: свободные диагонали
            mobility = 0
            for offset in R.MOVE_OFFSETS:
                for shift in range(1, field.size):
                    nx, ny = x + offset.x * shift, y + offset.y * shift
                    if not field.is_within(nx, ny) or field.type_at(nx, ny) != CheckerType.NONE:
                        break
                    mobility += 1
            advance_bonus += mobility * 0.02

        value = center_bonus + defense_bonus + advance_bonus
        if own_side == side:
            positional += value
        else:
            positional -= value

    return (my_score / enemy_score) + positional


# --- Движок ------------------------------------------------------------------

@dataclass
class Engine:
    '''Поиск лучшего хода с итеративным углублением'''

    rules: R.RuleSet
    max_depth: int = 3
    time_limit: Optional[float] = None
    noise_scale: float = 0.0
    cancel: Optional[threading.Event] = None
    progress: Optional[Callable] = None

    __nodes: int = dataclass_field(default=0, init=False, repr=False)
    __table: dict = dataclass_field(default_factory=dict, init=False, repr=False)
    __deadline: float = dataclass_field(default=inf, init=False, repr=False)
    __cancelled: bool = dataclass_field(default=False, init=False, repr=False)
    __killers: dict = dataclass_field(default_factory=dict, init=False, repr=False)

    # -- Вспомогательное --

    def __time_is_up(self) -> bool:
        if self.__cancelled:
            return True
        if self.cancel is not None and self.cancel.is_set():
            self.__cancelled = True
            return True
        if perf_counter() >= self.__deadline:
            self.__cancelled = True
            return True
        return False

    def __order_turns(self, field: Field, turns: list, depth: int) -> list:
        '''MVV-LVA ordering: взятия с наибольшим материалом жертвы и наименьшим атакующего.

        Один проход по ногам хода: заодно считаем количество взятий и
        определяем материал жертвы/атакующего, чтобы не вызывать
        capture_points дважды.
        '''
        def score(turn):
            # Считаем и материалы за один проход
            captured = 0
            victim_material = 0
            attacker_material = 0
            first_leg = turn[0]
            first_type = field.type_at(first_leg.from_x, first_leg.from_y)
            attacker_material = _material(first_type)

            for leg in turn:
                seen = set()
                for point in R.capture_points(field, leg):
                    key = (point.x, point.y)
                    if key in seen:
                        continue
                    seen.add(key)
                    captured += 1
                    v = _material(field.type_at(point.x, point.y))
                    if v > victim_material:
                        victim_material = v

            # MVV-LVA: взятие дамки (3) обычной (1) = 3*10 + 5 = 35
            mvv_lva = victim_material * 10 + (6 - attacker_material) if captured > 0 else 0

            # Превращения
            last = turn[-1]
            side = SideType.WHITE if first_type in WHITE_CHECKERS else SideType.BLACK
            promotion = 1 if (not R.is_queen(first_type)
                              and R.promotes(side, last.to_y, field.y_size)) else 0

            # Killers
            killer = 1 if (depth, turn[0]) == self.__killers.get(depth) else 0

            return (captured, mvv_lva, promotion, killer)

        return sorted(turns, key=score, reverse=True)

    def __store_tt(self, key, depth, flag, value):
        '''Записать результат в таблицу транспозиций'''
        existing = self.__table.get(key)
        if existing is not None and existing[0] > depth:
            return
        if existing is None and len(self.__table) >= MAX_TRANSPOSITION_ENTRIES:
            return
        self.__table[key] = (depth, flag, value)

    # -- Поиск (PVS — Principal Variation Search) --

    def __negamax(self, field: Field, side: SideType, depth: int,
                  alpha: float, beta: float) -> float:
        self.__nodes += 1
        if (self.__nodes & 1023) == 0 and self.__time_is_up():
            return evaluate_field(field, side)

        if depth <= 0:
            return evaluate_field(field, side)

        key = (R.position_key(field), side.value)
        entry = self.__table.get(key)
        if entry is not None:
            stored_depth, flag, value = entry
            if stored_depth >= depth:
                if flag == EXACT:
                    return value
                if flag == LOWER_BOUND and value >= beta:
                    return value
                if flag == UPPER_BOUND and value <= alpha:
                    return value

        turns = generate_turns(field, side, self.rules)
        if not turns:
            return -(MATE_SCORE - (self.max_depth - depth))

        turns = self.__order_turns(field, turns, depth)

        # PVS (Principal Variation Search)
        original_alpha = alpha
        best = -inf
        first = turns[0]

        # Первый ход — полный поиск с полным окном
        undo = apply_turn(field, first, self.rules)
        try:
            value = -self.__negamax(field, SideType.opposite(side), depth - 1, -beta, -alpha)
        finally:
            undo_turn(field, undo)

        best = value
        alpha = max(alpha, best)

        # Остальные ходы — нулевое окно, полный поиск при необходимости
        for turn in turns[1:]:
            if alpha >= beta:
                # Beta cutoff: лучший ход «убивает» окно — LOWER_BOUND
                self.__killers[depth] = (depth, first[0])
                self.__store_tt(key, depth, LOWER_BOUND, best)
                return best
            if self.__time_is_up():
                return best

            undo = apply_turn(field, turn, self.rules)
            try:
                # Null-window search: проверяем, проходится ли ход за alpha
                value = -self.__negamax(field, SideType.opposite(side), depth - 1, -alpha - 1, -alpha)
                # Re-search с полным окном, если null-window прошёл alpha
                if alpha < value < beta:
                    value = -self.__negamax(field, SideType.opposite(side),
                                        depth - 1, -beta, -alpha)
            finally:
                undo_turn(field, undo)

            if value > best:
                best = value
                alpha = max(alpha, best)

        if self.__cancelled:
            # Прерванный поиск: результат неполон, в таблицу не пишем
            return best

        if best <= original_alpha:
            flag = UPPER_BOUND
        elif best >= beta:
            flag = LOWER_BOUND
        else:
            flag = EXACT

        self.__store_tt(key, depth, flag, best)
        return best

    def __search_root(self, field: Field, side: SideType, turns: list, depth: int):
        '''Оценка всех корневых ходов на заданной глубине'''
        best_score = -inf
        best_turns = []
        ordered = self.__order_turns(field, turns, depth)

        for turn in ordered:
            undo = apply_turn(field, turn, self.rules)
            value = -self.__negamax(field, SideType.opposite(side), depth - 1, -inf, inf)
            undo_turn(field, undo)

            if self.__time_is_up():
                return best_score, best_turns, False

            if value > best_score:
                best_score = value
                best_turns = [turn]
            elif value == best_score:
                best_turns.append(turn)

        return best_score, best_turns, True

    def search(self, field: Field, side: SideType, root_moves: list = None) -> SearchResult:
        '''Найти лучший ход: итеративное углубление от 1 до max_depth.

        Каждая итерация проверяет, полностью ли пройдена заданная глубина.
        Если нет (время вышло) — лучшая позиция откатывается до
        предыдущей завершённой глубины. Это гарантирует детерминизм:
        на одном и том же лимите всегда выбирается тот же ход.
        '''
        started = perf_counter()
        self.__nodes = 0
        self.__cancelled = False
        self.__table.clear()
        self.__killers.clear()
        self.__deadline = started + self.time_limit if self.time_limit else inf

        turns = generate_turns(field, side, self.rules)
        if root_moves:
            # root_moves — одиночные шаги текущего полухода, а turns — полные
            # серии: сопоставляем по первому шагу, иначе серии из нескольких
            # шагов отфильтровываются и ИИ получает нелегальный выбор
            allowed = {(move.from_x, move.from_y, move.to_x, move.to_y) for move in root_moves}
            filtered = [turn for turn in turns
                        if (turn[0].from_x, turn[0].from_y, turn[0].to_x, turn[0].to_y) in allowed]
            turns = filtered or turns

        if not turns:
            return SearchResult(elapsed=perf_counter() - started)

        best_turn = turns[0]
        best_score = evaluate_field(field, side)
        reached_depth = 0

        for depth in range(1, max(1, self.max_depth) + 1):
            score, candidates, completed = self.__search_root(
                field, side, turns, depth
            )
            if not completed:
                # Итерация усечена по времени: частичный результат
                # не принимаем, оставляем последний завершённый. Это даёт
                # детерминизм — на фиксированном лимите всегда тот же ход.
                # Исключение: если ни одна глубина ещё не завершилась,
                # берём частичный лучший ход вместо произвольного первого.
                if reached_depth == 0 and candidates:
                    best_turn = candidates[0]
                    best_score = score
                break
            if candidates:
                best_turn = candidates[0]
                best_score = score
                reached_depth = depth
            if self.progress is not None:
                try:
                    self.progress(depth, self.max_depth, best_turn[0], best_score)
                except Exception:
                    pass
            if depth >= self.max_depth:
                break
            if abs(score) >= MATE_SCORE // 2:
                # Найден мат — углубляться незачем
                break

        # Осмысленная случайность: лёгкие уровни иногда выбирают чуть худшие ходы
        if self.noise_scale > 0 and len(turns) > 1 and not self.__time_is_up():
            scored = []
            for turn in turns:
                if self.__time_is_up():
                    scored = []
                    break
                undo = apply_turn(field, turn, self.rules)
                try:
                    value = -self.__negamax(field, SideType.opposite(side),
                                            max(0, reached_depth - 1), -inf, inf)
                finally:
                    undo_turn(field, undo)
                scored.append((value, turn))
            if scored:
                best_value = max(value for value, _ in scored)
                close = [turn for value, turn in scored if best_value - value <= self.noise_scale]
                if close:
                    best_turn = random.choice(close)

        return SearchResult(
            move=best_turn[0],
            turn=tuple(best_turn),
            score=best_score,
            depth=reached_depth,
            nodes=self.__nodes,
            elapsed=perf_counter() - started,
            cancelled=self.__cancelled,
        )
