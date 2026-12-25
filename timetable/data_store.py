"""
課程資料存取層（SQLite / Django ORM）

對外 API 與原先記憶體版相容，views 無需大改。
資料持久化於 SQLite，伺服器重啟後選課／收藏資料仍保留。
"""

from typing import List, Optional, Tuple
import threading

from django.db import IntegrityError, transaction
from django.db.models import Q

from .models import (
    MODULE_FINANCE,
    MODULE_INFO,
    COURSE_TYPE_REQUIRED,
    Course,
    CourseReview,
    Enrollment,
    Favorite,
    GraduationRequirement,
    ModuleCreditLimit,
    SchoolClass,
    Semester,
    StudentProfile,
    StudyRecord,
    UserCreditLimit,
    DEFAULT_CREDIT_FLOOR,
    DEFAULT_CREDIT_LIMIT,
)

# 對外仍可引用
__all__ = ["Course", "CourseDataStore", "course_store", "DEFAULT_CREDIT_LIMIT"]


SAMPLE_COURSES = [
    # 資訊工程系課程
    ("CS101", "程式設計(一)", "王教授", 1, 2, 4, 3, "必修", "資工一", 60),
    ("CS102", "離散數學", "李教授", 2, 2, 4, 3, "必修", "資工一", 60),
    ("CS103", "計算機概論", "張教授", 3, 6, 8, 3, "必修", "資工一", 60),
    ("CS201", "資料結構", "陳教授", 1, 6, 8, 3, "必修", "資工二", 55),
    ("CS202", "演算法", "林教授", 4, 2, 4, 3, "必修", "資工二", 55),
    ("CS203", "作業系統", "黃教授", 5, 2, 4, 3, "必修", "資工二", 55),
    ("CS301", "資料庫系統", "劉教授", 2, 6, 8, 3, "選修", "資工三", 50),
    ("CS302", "人工智慧", "吳教授", 3, 2, 4, 3, "選修", "資工三", 45),
    ("CS303", "機器學習", "鄭教授", 4, 6, 8, 3, "選修", "資工三", 40),
    ("CS304", "網路程式設計", "周教授", 1, 6, 8, 3, "選修", "資工三", 45),
    # 通識課程
    ("GE101", "中國文學欣賞", "文教授", 1, 2, 3, 2, "通識", "全校", 120),
    ("GE102", "英文寫作", "外教授", 2, 2, 3, 2, "通識", "全校", 100),
    ("GE103", "歷史與文化", "史教授", 3, 2, 3, 2, "通識", "全校", 100),
    ("GE104", "哲學與人生", "哲教授", 4, 2, 3, 2, "通識", "全校", 80),
    ("GE201", "經濟學原理", "經教授", 1, 6, 7, 2, "通識", "全校", 100),
    ("GE202", "心理學導論", "心教授", 2, 6, 7, 2, "通識", "全校", 90),
    ("GE203", "社會學概論", "社教授", 3, 6, 7, 2, "通識", "全校", 85),
    ("GE204", "環境科學", "環教授", 5, 6, 7, 2, "通識", "全校", 75),
    # 體育與藝術
    ("PE101", "體育(一)", "體教授", 2, 8, 9, 1, "必修", "全校", 50),
    ("PE102", "體育(二)", "運教授", 4, 8, 9, 1, "必修", "全校", 50),
    ("ART101", "音樂欣賞", "音教授", 3, 8, 9, 2, "選修", "全校", 60),
    ("ART102", "美術創作", "美教授", 5, 8, 9, 2, "選修", "全校", 40),
    # 測試用課程（小名額、時段衝突）
    ("TEST01", "進階專題研究", "專教授", 1, 3, 4, 2, "選修", "資工三", 2),
    ("TEST02", "獨立研究", "研教授", 1, 3, 5, 3, "選修", "資工三", 3),
]


class RequiredAssignResult(list):
    """這次新加入的必修名稱。空的代表沒有新課。"""

    def __init__(self, added=None, displaced=None, conflicts=None):
        super().__init__(added or [])
        self.displaced = list(dict.fromkeys(displaced or []))
        self.conflicts = list(dict.fromkeys(conflicts or []))


class CourseDataStore:
    """
    課程資料儲存管理（SQLite）
    使用單例模式；對外方法與舊版記憶體 API 相容。
    """
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self.lock = threading.RLock()
        self._initialized = True

    def ensure_seeded(self):
        """若資料庫尚無課程，寫入示範資料，並補上模組課程標記。"""
        if not Course.objects.exists():
            with self.lock:
                if not Course.objects.exists():
                    self._seed_sample_courses()
        self._ensure_module_courses()

    def _seed_sample_courses(self):
        Course.objects.bulk_create([
                Course(
                    course_id=cid,
                    name=name,
                    teacher=teacher,
                    weekday=weekday,
                    start_period=start,
                    end_period=end,
                    credits=credits,
                    course_type=ctype,
                    target_class=target,
                    total_quota=quota,
                    enrolled_count=0,
                )
                for cid, name, teacher, weekday, start, end, credits, ctype, target, quota
                in SAMPLE_COURSES
            ])

    def _ensure_module_courses(self):
        """標記資訊模組選修，並補上金融模組示範課。已存在的課不會被覆蓋內容。"""
        info_ids = ["CS301", "CS302", "CS303", "CS304"]
        if Course.objects.filter(course_id__in=info_ids).exclude(module=MODULE_INFO).exists():
            Course.objects.filter(course_id__in=info_ids).update(module=MODULE_INFO)
        finance_courses = [
            ("FIN201", "金融市場", "金教授", 5, 2, 4, 3, "選修", "全校", 40),
            ("FIN202", "投資學", "投教授", 4, 6, 8, 3, "選修", "全校", 40),
        ]
        present = set(
            Course.objects.filter(
                course_id__in=[row[0] for row in finance_courses]
            ).values_list("course_id", flat=True)
        )
        for cid, name, teacher, weekday, start, end, credits, ctype, target, quota in finance_courses:
            if cid in present:
                continue
            Course.objects.create(
                course_id=cid,
                name=name,
                teacher=teacher,
                weekday=weekday,
                start_period=start,
                end_period=end,
                credits=credits,
                course_type=ctype,
                module=MODULE_FINANCE,
                target_class=target,
                total_quota=quota,
                enrolled_count=0,
            )

    def get_course(self, course_id: str) -> Optional[Course]:
        self.ensure_seeded()
        try:
            return Course.objects.select_related(
                "school_class", "teacher", "classroom", "semester"
            ).prefetch_related("extra_meetings__classroom").get(pk=course_id)
        except Course.DoesNotExist:
            return None

    def current_semester(self):
        return Semester.objects.filter(is_current=True).first()

    def current_semester_label(self) -> str:
        semester = self.current_semester()
        if semester is None:
            return "本學期"
        return semester.name or semester.code

    def _limit_to_current(self, qs):
        semester = self.current_semester()
        if semester is None:
            return qs
        return qs.filter(semester=semester)

    def get_all_courses(self) -> List[Course]:
        self.ensure_seeded()
        return list(self._limit_to_current(Course.objects.all()))

    def search_courses(
        self, keyword: str = "", course_type: str = "", weekday: int = 0
    ) -> List[Course]:
        self.ensure_seeded()
        qs = self._limit_to_current(Course.objects.all())

        if keyword:
            qs = qs.filter(
                Q(name__icontains=keyword)
                | Q(teacher__name__icontains=keyword)
                | Q(course_id__icontains=keyword)
            )

        if course_type:
            qs = qs.filter(course_type=course_type)

        if weekday > 0:
            qs = qs.filter(Q(weekday=weekday) | Q(extra_meetings__weekday=weekday)).distinct()

        return list(qs.select_related("school_class", "teacher", "classroom", "semester").prefetch_related("extra_meetings__classroom"))

    def get_user_enrollments(self, user_id: str) -> List[Course]:
        self.ensure_seeded()
        if user_id:
            self.assign_required_courses(user_id)
        courses = list(
            self._limit_to_current(Course.objects.filter(enrollments__user_id=user_id))
            .select_related("school_class", "teacher", "classroom", "semester")
            .prefetch_related("extra_meetings__classroom")
            .order_by("weekday", "start_period")
        )
        locked = self.locked_required_ids(user_id) if user_id else set()
        for course in courses:
            course.required_locked = course.course_id in locked
        return courses

    def is_user_enrolled(self, user_id: str, course_id: str) -> bool:
        if user_id:
            self.assign_required_courses(user_id)
        return Enrollment.objects.filter(
            user_id=user_id, course_id=course_id
        ).exists()

    def _required_courses(self, class_name: str) -> List[Course]:
        class_name = (class_name or "").strip()
        if not class_name:
            return []
        self.ensure_seeded()
        return list(
            self._limit_to_current(Course.objects.filter(course_type=COURSE_TYPE_REQUIRED))
            .filter(Q(opens_to_all=True) | Q(school_class__name=class_name))
            .select_related("school_class", "teacher", "classroom", "semester")
            .prefetch_related("extra_meetings__classroom")
        )

    def locked_required_ids(self, user_id: str) -> set:
        class_name = self.student_class_name(user_id)
        if not class_name:
            return set()
        return {course.course_id for course in self._required_courses(class_name)}

    def student_class_name(self, user_id: str) -> str:
        profile = (
            StudentProfile.objects.select_related("school_class").filter(pk=user_id).first()
        )
        return profile.class_name if profile else ""

    def is_required_locked(self, user_id: str, course: Course) -> bool:
        class_name = self.student_class_name(user_id)
        if not class_name or course.course_type != COURSE_TYPE_REQUIRED:
            return False
        return course.opens_to_all or course.target_class == class_name

    def assign_required_courses(self, user_id: str) -> "RequiredAssignResult":
        """把學生班級與全校的必修加進課表。名額不擋。

        與目前必修衝堂的選修會退掉，避免課表藏起其中一門。
        兩門必修撞期則都留下，由課表並排顯示。
        """
        class_name = self.student_class_name(user_id)
        missing_ids = [
            course.pk
            for course in self._required_courses(class_name)
            if not Enrollment.objects.filter(user_id=user_id, course_id=course.pk).exists()
        ]
        if not missing_ids:
            return RequiredAssignResult()
        added = []
        displaced = []
        conflicts = []
        with self.lock:
            with transaction.atomic():
                already = set(
                    Enrollment.objects.filter(user_id=user_id, course_id__in=missing_ids)
                    .values_list("course_id", flat=True)
                )
                for course in Course.objects.select_for_update().filter(pk__in=missing_ids):
                    if course.pk in already:
                        continue
                    for other in self._overlapping_enrolled(user_id, course):
                        if self.is_required_locked(user_id, other):
                            conflicts.append(other.name)
                            continue
                        dropped, _message = self.drop_course(user_id, other.course_id, force=True)
                        if dropped:
                            displaced.append(other.name)
                    try:
                        Enrollment.objects.create(user_id=user_id, course=course)
                    except IntegrityError:
                        continue
                    course.enrolled_count += 1
                    course.save(update_fields=["enrolled_count"])
                    self.ensure_enrollment_study_record(user_id, course)
                    added.append(course.name)
                if added and displaced:
                    note = "必修已加入課表，衝堂的課程已退選：" + "、".join(dict.fromkeys(displaced)) + "。"
                    StudentProfile.objects.filter(pk=user_id).update(schedule_note=note)
        return RequiredAssignResult(added, displaced, conflicts)

    def consume_schedule_note(self, user_id: str) -> List[str]:
        profile = StudentProfile.objects.filter(pk=user_id).only("schedule_note").first()
        if profile is None or not profile.schedule_note:
            return []
        note = profile.schedule_note
        StudentProfile.objects.filter(pk=user_id).update(schedule_note="")
        return [note]

    def required_overlap_notes(self, courses: List[Course]) -> List[str]:
        notes = []
        seen = set()
        locked = [course for course in courses if getattr(course, "required_locked", False)]
        for index, course in enumerate(locked):
            for other in locked[index + 1:]:
                if not course.overlaps_course(other):
                    continue
                key = tuple(sorted((course.course_id, other.course_id)))
                if key in seen:
                    continue
                seen.add(key)
                notes.append(
                    f"必修「{course.name}」與「{other.name}」上課時間重疊，請聯絡管理員調整上課時間。"
                )
        return notes

    def _overlapping_enrolled(self, user_id: str, course: Course) -> List[Course]:
        overlaps = []
        enrolled = (
            Course.objects.filter(enrollments__user_id=user_id)
            .exclude(pk=course.pk)
            .prefetch_related("extra_meetings__classroom")
        )
        for existing in enrolled:
            if course.overlaps_course(existing):
                overlaps.append(existing)
        return overlaps

    def _get_credit_rule(self, user_id: str) -> UserCreditLimit:
        rule, _ = UserCreditLimit.objects.get_or_create(
            user_id=user_id,
            defaults={
                "credit_limit": DEFAULT_CREDIT_LIMIT,
                "credit_floor": DEFAULT_CREDIT_FLOOR,
            },
        )
        return rule

    def get_user_credit_limit(self, user_id: str) -> int:
        if not user_id:
            return DEFAULT_CREDIT_LIMIT
        return self._get_credit_rule(user_id).credit_limit

    def get_user_credit_floor(self, user_id: str) -> int:
        if not user_id:
            return DEFAULT_CREDIT_FLOOR
        return self._get_credit_rule(user_id).credit_floor

    def set_user_credit_limit(self, user_id: str, limit: int) -> bool:
        if limit <= 0:
            return False
        UserCreditLimit.objects.update_or_create(
            user_id=user_id, defaults={"credit_limit": limit}
        )
        return True

    def module_rules(self) -> List[ModuleCreditLimit]:
        """後台新增的模組都會列在這裡。資訊、金融若還沒有，會先補上。"""
        for name in (MODULE_INFO, MODULE_FINANCE):
            ModuleCreditLimit.objects.get_or_create(
                module=name,
                defaults={"min_credits": 0, "max_credits": 0},
            )
        return list(ModuleCreditLimit.objects.order_by("module"))

    def get_module_credit_limit(self, module: str) -> ModuleCreditLimit:
        rule, _ = ModuleCreditLimit.objects.get_or_create(
            module=module,
            defaults={"min_credits": 0, "max_credits": 0},
        )
        return rule

    def module_credits(self, user_id: str, module: str) -> int:
        return sum(
            Enrollment.objects.filter(
                user_id=user_id, course__module=module
            ).values_list("course__credits", flat=True)
        )

    def _chosen_module(self, user_id: str) -> str:
        if not user_id:
            return ""
        profile = StudentProfile.objects.filter(pk=user_id).only("module").first()
        return ((profile.module if profile else "") or "").strip()

    def _module_limit_message(self, user_id: str, course: Course, adding: bool) -> Optional[str]:
        chosen = self._chosen_module(user_id)
        if not course.module or (chosen and chosen != course.module):
            return None
        rule = ModuleCreditLimit.objects.filter(pk=course.module).first()
        if rule is None:
            return None
        current = self.module_credits(user_id, course.module)
        after = current + course.credits if adding else current - course.credits
        if adding and rule.max_credits and after > rule.max_credits:
            return (
                f"超過{course.module}模組學分上限：目前 {current} 學分，"
                f"選課後將達 {after} 學分，上限為 {rule.max_credits} 學分。"
            )
        if (not adding) and rule.min_credits and after < rule.min_credits:
            return (
                f"低於{course.module}模組學分下限：退選後將剩 {after} 學分，"
                f"下限為 {rule.min_credits} 學分。請聯絡管理員協助退選。"
            )
        return None

    def get_module_limit_notes(self, user_id: str) -> List[str]:
        """已選課程超出管理員後來調整的上下限時，只提示，不退選。"""
        notes = []
        chosen = self._chosen_module(user_id)
        for rule in self.module_rules():
            if chosen and rule.module != chosen:
                continue
            module = rule.module
            current = self.module_credits(user_id, module)
            if rule.max_credits and current > rule.max_credits:
                notes.append(
                    f"{module}模組目前 {current} 學分，已超過管理員設定的上限 "
                    f"{rule.max_credits} 學分。已選課程會保留，不會自動退選。"
                )
            elif rule.min_credits and current and current < rule.min_credits:
                notes.append(
                    f"{module}模組目前 {current} 學分，低於管理員設定的下限 "
                    f"{rule.min_credits} 學分。已選課程會保留，不會自動退選。"
                )
        return notes

    def eligibility_for_courses(self, user_id: str, courses: List[Course]) -> dict:
        """用同一份已選課、學分與模組資料，一次判斷多門課能不能選。"""
        enrolled = self.get_user_enrollments(user_id) if user_id else []
        total_credits = sum(course.credits for course in enrolled)
        credit_limit = self.get_user_credit_limit(user_id)
        rules = {rule.module: rule for rule in self.module_rules()}
        module_totals = {
            module: self.module_credits(user_id, module) for module in rules
        } if user_id else {module: 0 for module in rules}
        chosen = self._chosen_module(user_id)
        decisions = {}
        for course in courses:
            decisions[course.course_id] = self._eligibility_from_cache(
                course, enrolled, total_credits, credit_limit, rules, module_totals, chosen
            )
        return decisions

    def _eligibility_from_cache(
        self, course, enrolled, total_credits, credit_limit, rules, module_totals, chosen=""
    ) -> Tuple[bool, str]:
        if course.semester_id and not course.semester.is_current:
            return False, "這不是目前學期的課程"
        if any(existing.course_id == course.course_id for existing in enrolled):
            return False, "您已經選過這門課程"
        if course.is_full:
            return False, f"課程已額滿（{course.total_quota}/{course.total_quota}）"
        for existing in enrolled:
            if not course.overlaps_course(existing):
                continue
            return (
                False,
                f"時間衝突：與「{existing.name}」（{existing.get_time_display()}）衝堂",
            )
        rule = None if chosen and chosen != course.module else rules.get(course.module)
        if rule is not None and rule.max_credits:
            current = module_totals.get(course.module, 0)
            after = current + course.credits
            if after > rule.max_credits:
                return (
                    False,
                    f"超過{course.module}模組學分上限：目前 {current} 學分，"
                    f"選課後將達 {after} 學分，上限為 {rule.max_credits} 學分。",
                )
        after = total_credits + course.credits
        if after > credit_limit:
            extra = after - credit_limit
            return (
                True,
                f"可以選課！選課後共 {after} 學分，超過上限 {extra} 學分。"
                "超出的學分不一定都能認列，請自行確認。",
            )
        return True, f"可以選課！選課後將有 {after} 學分"

    def check_enrollment_eligibility(
        self, user_id: str, course_id: str
    ) -> Tuple[bool, str]:
        course = self.get_course(course_id)
        if not course:
            return False, "課程不存在"
        return self.eligibility_for_courses(user_id, [course])[course.course_id]

    def enroll_course(self, user_id: str, course_id: str) -> Tuple[bool, str]:
        self.ensure_seeded()
        with self.lock:
            with transaction.atomic():
                try:
                    course = (
                        Course.objects.select_for_update(of=("self",)).select_related("semester").get(pk=course_id)
                    )
                except Course.DoesNotExist:
                    return False, "課程不存在"

                if course.semester_id and not course.semester.is_current:
                    return False, "這不是目前學期的課程"

                if Enrollment.objects.filter(
                    user_id=user_id, course=course
                ).exists():
                    return False, "您已經選過這門課程"

                if course.enrolled_count >= course.total_quota:
                    return False, f"課程已額滿（{course.total_quota}/{course.total_quota}）"

                conflict_course = self._check_time_conflict(user_id, course)
                if conflict_course:
                    return (
                        False,
                        f"時間衝突：與「{conflict_course.name}」（{conflict_course.get_time_display()}）衝堂",
                    )

                current_credits = self.get_user_total_credits(user_id)
                credit_limit = self.get_user_credit_limit(user_id)
                over_limit = current_credits + course.credits > credit_limit

                module_message = self._module_limit_message(user_id, course, adding=True)
                if module_message:
                    return False, module_message

                try:
                    Enrollment.objects.create(user_id=user_id, course=course)
                except IntegrityError:
                    return False, "您已經選過這門課程"
                course.enrolled_count += 1
                course.save(update_fields=["enrolled_count"])
                self.ensure_enrollment_study_record(user_id, course)

                message = f"選課成功！剩餘名額：{course.remaining_quota}"
                if over_limit:
                    message += "。已超過學分上限，超出的學分不一定能認列，請自行確認"
                return True, message

    def drop_course(
        self, user_id: str, course_id: str, force: bool = False
    ) -> Tuple[bool, str]:
        with self.lock:
            with transaction.atomic():
                try:
                    course = Course.objects.select_for_update().get(pk=course_id)
                except Course.DoesNotExist:
                    return False, "課程不存在"

                enrollment = (
                    Enrollment.objects.select_for_update()
                    .filter(user_id=user_id, course=course)
                    .first()
                )
                if enrollment is None:
                    return False, "您尚未選修此課程"

                if not force and self.is_required_locked(user_id, course):
                    return False, "必修課程不可退選。"

                if not force:
                    current_credits = self.get_user_total_credits(user_id)
                    credit_floor = self.get_user_credit_floor(user_id)
                    remaining = current_credits - course.credits
                    if remaining < credit_floor:
                        return (
                            False,
                            f"低於學分下限：目前 {current_credits} 學分，退選後將剩 "
                            f"{remaining} 學分，下限為 {credit_floor} 學分。"
                            "請聯絡管理員協助退選。",
                        )
                    module_message = self._module_limit_message(
                        user_id, course, adding=False
                    )
                    if module_message:
                        return False, module_message

                enrollment.delete()
                if course.enrolled_count > 0:
                    course.enrolled_count -= 1
                    course.save(update_fields=["enrolled_count"])
                self.remove_current_study_record(user_id, course.course_id)

                return True, "退選成功"

    def ensure_enrollment_study_record(self, user_id: str, course: Course) -> None:
        """選課寫入一筆正在修的歷年紀錄，方便管理員改成已通過。已有紀錄則不覆寫。"""
        if StudyRecord.objects.filter(
            user_id=user_id, course_code=course.course_id
        ).exists():
            return
        StudyRecord.objects.create(
            user_id=user_id,
            course=course,
            course_code=course.course_id,
            course_name=course.name,
            credits=course.credits,
            course_type=course.course_type,
            module=course.module or "",
            semester="本學期",
            status=StudyRecord.STATUS_IN_PROGRESS,
        )

    def sync_enrollment_study_records(self) -> None:
        """補上已選、但還沒有歷年紀錄的課。只處理還存在的帳號。"""
        from django.contrib.auth.models import User

        valid_ids = {str(pk) for pk in User.objects.values_list("pk", flat=True)}
        existing = set(StudyRecord.objects.values_list("user_id", "course_code"))
        missing = []
        for enrollment in Enrollment.objects.select_related("course"):
            if enrollment.user_id not in valid_ids:
                continue
            key = (enrollment.user_id, enrollment.course_id)
            if key in existing:
                continue
            course = enrollment.course
            missing.append(
                StudyRecord(
                    user_id=enrollment.user_id,
                    course=course,
                    course_code=course.course_id,
                    course_name=course.name,
                    credits=course.credits,
                    course_type=course.course_type,
                    module=course.module or "",
                    semester="本學期",
                    status=StudyRecord.STATUS_IN_PROGRESS,
                )
            )
            existing.add(key)
        if missing:
            StudyRecord.objects.bulk_create(missing)

    def remove_current_study_record(self, user_id: str, course_id: str) -> None:
        """退選只拿掉還在修的那一筆。已通過、未通過、已過但不認列都留著。"""
        StudyRecord.objects.filter(
            user_id=user_id,
            course_code=course_id,
            status=StudyRecord.STATUS_IN_PROGRESS,
        ).delete()

    def _check_time_conflict(
        self, user_id: str, new_course: Course
    ) -> Optional[Course]:
        enrolled_courses = self.get_user_enrollments(user_id)

        for existing_course in enrolled_courses:
            if new_course.overlaps_course(existing_course):
                return existing_course
        return None

    @staticmethod
    def _periods_overlap(start1: int, end1: int, start2: int, end2: int) -> bool:
        return not (end1 < start2 or end2 < start1)

    def get_graduation_requirement(self) -> GraduationRequirement:
        rule, _ = GraduationRequirement.objects.get_or_create(
            pk=1,
            defaults={
                "total_credits": 128,
                "required_credits": 60,
                "elective_credits": 40,
                "general_credits": 28,
            },
        )
        return rule

    def get_graduation_summary(self, user_id: str) -> dict:
        """已取得只算歷年「已通過」。已過但不認列不計入。本學期選課另計為正在修。"""
        rule = self.get_graduation_requirement()
        passed = {"必修": 0, "選修": 0, "通識": 0}
        passed_codes = set()
        unrecognized_total = 0
        for record in StudyRecord.objects.filter(user_id=user_id):
            if record.status == StudyRecord.STATUS_UNRECOGNIZED:
                unrecognized_total += record.credits
                if record.course_code:
                    passed_codes.add(record.course_code)
                continue
            if record.status != StudyRecord.STATUS_PASSED:
                continue
            if record.course_type in passed:
                passed[record.course_type] += record.credits
            if record.course_code:
                passed_codes.add(record.course_code)

        in_progress = {"必修": 0, "選修": 0, "通識": 0}
        for course in self.get_user_enrollments(user_id):
            if course.course_id in passed_codes:
                continue
            if course.course_type in in_progress:
                in_progress[course.course_type] += course.credits

        earned_total = sum(passed.values())

        def gap(have, need):
            return max(need - have, 0)

        return {
            "total_required": rule.total_credits,
            "earned_total": earned_total,
            "remaining_total": gap(earned_total, rule.total_credits),
            "required": {
                "need": rule.required_credits,
                "earned": passed["必修"],
                "gap": gap(passed["必修"], rule.required_credits),
                "in_progress": in_progress["必修"],
            },
            "elective": {
                "need": rule.elective_credits,
                "earned": passed["選修"],
                "gap": gap(passed["選修"], rule.elective_credits),
                "in_progress": in_progress["選修"],
            },
            "general": {
                "need": rule.general_credits,
                "earned": passed["通識"],
                "gap": gap(passed["通識"], rule.general_credits),
                "in_progress": in_progress["通識"],
            },
            "in_progress_total": sum(in_progress.values()),
            "unrecognized_total": unrecognized_total,
        }

    def class_names(self, extra: str = "") -> List[str]:
        """學生可選的班級。來自後台班級清單，不含全校。"""
        self.ensure_seeded()
        names = list(SchoolClass.objects.order_by("name").values_list("name", flat=True))
        extra = (extra or "").strip()
        if extra and extra not in names and extra != "全校":
            names.append(extra)
        return names

    def is_profile_complete(self, user) -> bool:
        profile = StudentProfile.objects.filter(pk=str(user.pk)).first()
        name = (user.get_full_name() or "").strip()
        return bool(profile and profile.student_number and profile.school_class_id and name)

    def save_student_identity(
        self, user, name: str, student_number: str, class_name: str
    ) -> List[str]:
        """寫入姓名、學號與班級。學號一旦有值就不再從這裡改。"""
        user.first_name = name
        user.last_name = ""
        user.save(update_fields=["first_name", "last_name"])
        profile, _ = StudentProfile.objects.get_or_create(user_id=str(user.pk))
        if not profile.student_number:
            profile.student_number = student_number
        profile.class_name = class_name
        profile.save(update_fields=["student_number", "school_class"])
        return self.assign_required_courses(str(user.pk))

    def get_student_module(self, user_id: str) -> str:
        profile, _ = StudentProfile.objects.get_or_create(user_id=user_id)
        return profile.module

    def set_student_module(self, user_id: str, module: str) -> bool:
        module = (module or "").strip()
        if not ModuleCreditLimit.objects.filter(pk=module).exists():
            return False
        StudentProfile.objects.update_or_create(
            user_id=user_id, defaults={"module": module}
        )
        return True

    def get_notification_prefs(self, user_id: str) -> dict:
        profile, _ = StudentProfile.objects.get_or_create(user_id=user_id)
        return {
            "notify_at_floor": profile.notify_at_floor,
            "notify_near_floor": profile.notify_near_floor,
            "notify_at_limit": profile.notify_at_limit,
        }

    def set_avatar(self, user_id: str, uploaded) -> None:
        """只寫入這個 user_id 的頭貼。呼叫端必須傳入目前登入者。"""
        from django.core.files.base import ContentFile

        profile, _ = StudentProfile.objects.get_or_create(user_id=user_id)
        if profile.avatar:
            profile.avatar.delete(save=False)
        extension = getattr(uploaded, "verified_extension", ".jpg")
        profile.avatar.save(
            f"{user_id}{extension}",
            ContentFile(uploaded.read()),
            save=True,
        )

    def set_notification_prefs(self, user_id: str, posted) -> None:
        StudentProfile.objects.update_or_create(
            user_id=user_id,
            defaults={
                "notify_at_floor": posted.get("notify_at_floor") == "on",
                "notify_near_floor": posted.get("notify_near_floor") == "on",
                "notify_at_limit": posted.get("notify_at_limit") == "on",
            },
        )

    def get_module_summary(self, user_id: str) -> dict:
        """另一模組已通過學分，最多認列到上限，超出部分不計。"""
        self._ensure_module_courses()
        rule = self.get_graduation_requirement()
        mine = self.get_student_module(user_id)
        names = [item.module for item in self.module_rules()]
        if mine not in names:
            mine = ""
        other = ""
        if mine == MODULE_INFO:
            other = MODULE_FINANCE
        elif mine == MODULE_FINANCE:
            other = MODULE_INFO

        other_passed = 0
        if other:
            records = StudyRecord.objects.filter(
                user_id=user_id, status=StudyRecord.STATUS_PASSED
            ).select_related("course")
            for record in records:
                record_module = record.module
                if not record_module and record.course_id:
                    record_module = record.course.module
                if record_module == other:
                    other_passed += record.credits

        cap = rule.recognition_cap
        return {
            "mine": mine,
            "other": other,
            "cap": cap,
            "other_passed": other_passed,
            "recognized": min(other_passed, cap),
            "overflow": max(other_passed - cap, 0),
            "rows": self._module_credit_rows(user_id),
            "modules": names,
        }

    def _module_credit_rows(self, user_id: str) -> List[dict]:
        """每個模組的已通過、正在修，以及距離下限還差多少。已過但不認列不計入。"""
        buckets = {
            rule.module: {"passed": 0, "unrecognized": 0, "in_progress": 0, "settled": set()}
            for rule in self.module_rules()
        }
        records = StudyRecord.objects.filter(user_id=user_id).select_related("course")
        for record in records:
            record_module = record.module
            if not record_module and record.course_id:
                record_module = record.course.module
            bucket = buckets.get(record_module)
            if bucket is None:
                continue
            if record.status == StudyRecord.STATUS_PASSED:
                bucket["passed"] += record.credits
                bucket["settled"].add(record.course_code)
            elif record.status == StudyRecord.STATUS_UNRECOGNIZED:
                bucket["unrecognized"] += record.credits
                bucket["settled"].add(record.course_code)
        for course in self.get_user_enrollments(user_id):
            bucket = buckets.get(course.module)
            if bucket is None or course.course_id in bucket["settled"]:
                continue
            bucket["in_progress"] += course.credits
        rows = []
        for rule in self.module_rules():
            bucket = buckets[rule.module]
            gap = max(rule.min_credits - bucket["passed"], 0) if rule.min_credits else 0
            over = max(bucket["passed"] - rule.max_credits, 0) if rule.max_credits else 0
            rows.append({
                "module": rule.module,
                "passed": bucket["passed"],
                "in_progress": bucket["in_progress"],
                "unrecognized": bucket["unrecognized"],
                "min_label": str(rule.min_credits) if rule.min_credits else "不限制",
                "max_label": str(rule.max_credits) if rule.max_credits else "不限制",
                "gap": gap,
                "over": over,
            })
        return rows

    def get_study_history(self, user_id: str) -> List[dict]:
        """歷年紀錄加上本學期選課（顯示為正在修）。"""
        self.ensure_seeded()
        rows = []
        for record in StudyRecord.objects.filter(user_id=user_id):
            rows.append({
                "semester": record.semester,
                "course_code": record.course_code,
                "course_name": record.course_name,
                "credits": record.credits,
                "course_type": record.course_type,
                "status": record.status,
                "status_label": record.get_status_display(),
            })
        recorded = {
            row["course_code"]
            for row in rows
            if row["status"] in (
                StudyRecord.STATUS_PASSED,
                StudyRecord.STATUS_UNRECOGNIZED,
                StudyRecord.STATUS_IN_PROGRESS,
            )
        }
        for course in self.get_user_enrollments(user_id):
            if course.course_id in recorded:
                continue
            rows.append({
                "semester": "本學期",
                "course_code": course.course_id,
                "course_name": course.name,
                "credits": course.credits,
                "course_type": course.course_type,
                "status": StudyRecord.STATUS_IN_PROGRESS,
                "status_label": "正在修",
            })
        codes = {row["course_code"] for row in rows}
        existing = set(
            Course.objects.filter(course_id__in=codes).values_list("course_id", flat=True)
        )
        for row in rows:
            row["detail_id"] = row["course_code"] if row["course_code"] in existing else ""
        rows.sort(key=lambda row: (row["semester"], row["course_code"]), reverse=True)
        return rows

    def can_review_course(self, user_id: str, course_id: str) -> bool:
        if not user_id:
            return False
        if self.is_user_enrolled(user_id, course_id):
            return True
        return StudyRecord.objects.filter(
            user_id=user_id, course_code=course_id
        ).exists()

    def get_user_review(self, user_id: str, course_id: str):
        if not user_id:
            return None
        return CourseReview.objects.filter(
            user_id=user_id, course_id=course_id
        ).first()

    def save_review(
        self, user_id: str, course_id: str, homework: str, exam: str
    ) -> Tuple[bool, str]:
        course = self.get_course(course_id)
        if not course:
            return False, "課程不存在"
        if not self.can_review_course(user_id, course_id):
            return False, "選修過或有修課紀錄才能評價"
        homework_values = {item[0] for item in CourseReview.HOMEWORK_CHOICES}
        exam_values = {item[0] for item in CourseReview.EXAM_CHOICES}
        if homework not in homework_values or exam not in exam_values:
            return False, "請選擇作業量與考試難度"
        CourseReview.objects.update_or_create(
            user_id=user_id,
            course=course,
            defaults={"homework": homework, "exam": exam},
        )
        return True, "已儲存課程評價"

    def get_review_summaries(self, course_ids: List[str]) -> dict:
        buckets = {}
        for review in CourseReview.objects.filter(course_id__in=course_ids):
            bucket = buckets.setdefault(
                review.course_id,
                {"count": 0, "homework": {}, "exam": {}},
            )
            bucket["count"] += 1
            bucket["homework"][review.homework] = bucket["homework"].get(review.homework, 0) + 1
            bucket["exam"][review.exam] = bucket["exam"].get(review.exam, 0) + 1

        def mode(counts: dict) -> str:
            return max(counts, key=counts.get)

        summaries = {}
        for course_id, bucket in buckets.items():
            summaries[course_id] = {
                "count": bucket["count"],
                "homework": mode(bucket["homework"]),
                "exam": mode(bucket["exam"]),
            }
        return summaries

    def get_user_total_credits(self, user_id: str) -> int:
        enrolled_courses = self.get_user_enrollments(user_id)
        return sum(course.credits for course in enrolled_courses)

    def is_course_favorited(self, user_id: str, course_id: str) -> bool:
        return Favorite.objects.filter(
            user_id=user_id, course_id=course_id
        ).exists()

    def add_favorite(self, user_id: str, course_id: str) -> Tuple[bool, str]:
        with self.lock:
            course = self.get_course(course_id)
            if not course:
                return False, "課程不存在"

            if self.is_course_favorited(user_id, course_id):
                return False, "您已經收藏過這門課程"

            try:
                Favorite.objects.create(user_id=user_id, course=course)
            except IntegrityError:
                return False, "您已經收藏過這門課程"
            return True, f"已收藏「{course.name}」"

    def remove_favorite(self, user_id: str, course_id: str) -> Tuple[bool, str]:
        with self.lock:
            course = self.get_course(course_id)
            if not course:
                return False, "課程不存在"

            deleted, _ = Favorite.objects.filter(
                user_id=user_id, course=course
            ).delete()
            if not deleted:
                return False, "您尚未收藏此課程"

            return True, f"已取消收藏「{course.name}」"

    def get_user_favorites(self, user_id: str) -> List[Course]:
        self.ensure_seeded()
        return list(Course.objects.filter(favorites__user_id=user_id))

    def get_free_periods(self, user_id: str):
        """計算空堂節次（保留 API，目前首頁未使用）"""
        enrolled_courses = self.get_user_enrollments(user_id)
        free_periods = {weekday: list(range(1, 14)) for weekday in range(1, 8)}
        for course in enrolled_courses:
            for slot in course.time_slots():
                for period in range(slot["start_period"], slot["end_period"] + 1):
                    day = free_periods[slot["weekday"]]
                    if period in day:
                        day.remove(period)
        return free_periods


# 全域單例（延遲連線資料庫，首次操作時才 seed）
course_store = CourseDataStore()
