import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from flask import abort

from sqlalchemy.engine import make_url

from .dispatch.core.ingress import dispatch_event
from .dispatch.persistence.migrations import (
    cleanup_fp_migration_backups,
    migrate_fp_v4_to_v5,
    migrate_fp_v5_to_v6,
    migrate_fp_v6_to_v7,
    migrate_fp_v7_to_v8,
    secure_fp_migration_backups,
    vacuum_and_check_fp_database,
    validate_fp_v8_schema,
)
from .mod_fp_dispatch import PageFPDispatch
from .model import ModelFPItem
from .setup import *


class ModuleFP(PluginModuleBase):

    def __init__(self, P: Any) -> None:
        """GDS 변경사항 모듈과 Dispatch 관리 페이지를 초기화한다."""
        super().__init__(P, name='fp', first_menu='setting')
        self.db_default = {
            f'{self.name}_db_version' : '8',
            f'{self.name}_use_plexscan' : 'False',
            f'{self.name}_use_shyniscan' : 'False',
            f'{self.name}_ignore_rule' : '',
            f'{self.name}_change_rule' : '',
            f'{self.name}_plex_ignore_rule' : '',
            f'{self.name}_plex_change_rule' : '',
            f'{self.name}_shyni_ignore_rule' : '',
            f'{self.name}_shyni_change_rule' : '',
            f'{self.name}_rule_split_seeded' : '',
            'fp_item_last_list_option': '',
            f'{self.name}_db_delete_day' : '30',
            f'{self.name}_db_auto_delete' : 'False',
            f'{self.name}_broadcast_path' : '/ROOT/GDRIVE/VIDEO',
        }
        self.web_list_model = ModelFPItem
        self._migration_ready = False
        self._migration_error = 'GDS Tool FP DB 초기화가 아직 완료되지 않았습니다.'
        self.set_page_list([PageFPDispatch])

    def process_discord_data(self, data: dict[str, Any]) -> None:
        """수신 이벤트를 저장하고 설정에 따라 플렉스 스캔과 Dispatch를 실행한다."""
        if not self._migration_ready:
            P.logger.error(
                'GDS Tool FP 이벤트 처리를 차단했습니다: %s',
                self._migration_error,
            )
            return

        db_item = ModelFPItem.process_discord_data(data)
        if db_item is None:
            return

        # Plex/Shyni 스캔과 Dispatch가 독립적으로 진행될 수 있도록 분리한다.
        # 경로 무시·변경 규칙은 대상(Plex/Shyni)별로 따로 적용한다.
        sent = False
        enabled_count = 0
        ignored_count = 0
        local_path = None
        for target, package_name in (('plex', 'plex_mate'), ('shyni', 'shyni_mate')):
            if not P.ModelSetting.get_bool(f'{self.name}_use_{target}scan'):
                continue
            enabled_count += 1
            try:
                ignore_list = P.ModelSetting.get_list(f'{self.name}_{target}_ignore_rule')
                ignored = any(
                    ignore and ignore in (db_item.gds_path or '')
                    for ignore in ignore_list
                )
                if ignored:
                    ignored_count += 1
                    continue
                ret = db_item.gds_path or ''
                for rule in P.ModelSetting.get_list(f'{self.name}_{target}_change_rule'):
                    if '|' not in rule:
                        continue
                    src, dst = rule.split('|', 1)
                    src = src.strip()
                    if src:
                        ret = ret.replace(src, dst.strip())
                if not ret:
                    continue
                if not ret.startswith('/'):
                    ret = ret.replace('/', '\\')
                plugin = F.PluginManager.get_plugin_instance(package_name)
                if plugin is None:
                    raise RuntimeError(f'{package_name} 플러그인을 찾을 수 없습니다.')
                plugin.ModelScanItem(
                    ret,
                    mode=db_item.scan_mode,
                    callback_id=f"gds_tool_{db_item.id}",
                    # 콜백은 /api/ 경로로 받는다. 프레임워크 check_api가
                    # POST 폼 데이터의 apikey를 검증하므로, 인증 없는
                    # status 주입(Stored XSS 체인)이 막힌다. 전송 측
                    # plex_mate·shyni_mate가 apikey를 폼에 넣어 보낸다.
                    callback_url=urljoin(
                        F.SystemModelSetting.get('ddns'),
                        "/gds_tool/api/fp/scan_completed",
                    ),
                ).save()
                sent = True
                # local_path는 컬럼이 하나뿐이라 대표 경로 하나만 남긴다.
                # 둘 다 전송했는데 변환 경로가 서로 다르면 Shyni 쪽 경로를 우선한다.
                if target == 'shyni' or local_path is None:
                    local_path = ret
            except Exception:
                P.logger.exception(f"{package_name} 스캔 요청 오류")

        if local_path is not None:
            db_item.local_path = local_path
        if sent:
            db_item.status = "SCAN_REQUEST"
            db_item.save()
        elif enabled_count > 0 and ignored_count == enabled_count:
            db_item.status = 'IGNORE'
            db_item.save()

        if P.ModelSetting.get_bool(f'{self.name}_use_dispatch'):
            try:
                dispatch_event(db_item, data)
            except Exception:
                P.logger.exception("GDS Dispatch 오류")

    def process_command(self, command, arg1, arg2, arg3, req):
        if not self._migration_ready:
            return jsonify({
                'ret': 'error',
                'msg': f'GDS Tool DB 초기화 실패로 요청을 차단했습니다: {self._migration_error}',
            }), 503
        if command == 'broadcast':
            arg2 = arg2.rstrip('/')
            P.ModelSetting.set(f'{self.name}_broadcast_path', arg2)
            return self.do_broadcast(arg2, arg1)

    def process_normal(self, sub, req):
        if not self._migration_ready:
            return jsonify({
                'ret': 'error',
                'msg': f'GDS Tool DB 초기화 실패로 요청을 차단했습니다: {self._migration_error}',
            }), 503
        if sub == 'scan_completed':
            # 옛 콜백 경로다. 새 콜백은 /api/fp/scan_completed를 쓴다.
            # 이미 등록된 항목의 콜백이 이 경로로 올 수 있어 유지하되,
            # apikey 검증은 그대로 적용한다.
            P.logger.warning(
                '사용 중단 예정인 콜백 경로입니다: /normal/fp/scan_completed. '
                '/api/fp/scan_completed 경로를 사용하세요.'
            )
            if F.SystemModelSetting.get_bool('use_apikey'):
                apikey = req.form.get('apikey') or req.args.get('apikey')
                if apikey != F.SystemModelSetting.get('apikey'):
                    return jsonify({'ret': 'error', 'msg': 'Invalid API key'}), 403
            return self.process_api(sub, req)

    def process_api(self, sub, req):
        if not self._migration_ready:
            return jsonify({
                'ret': 'error',
                'msg': f'GDS Tool DB 초기화 실패로 요청을 차단했습니다: {self._migration_error}',
            }), 503
        if sub == 'scan_completed':
            callback_id = req.form.get('callback_id', '')
            status = req.form.get('status', '')
            # status는 목록 화면에 표시되므로 허용된 완료 상태만 받는다.
            # 임의 문자열을 저장하면 Stored XSS의 재료가 된다.
            allowed_status = {
                'FINISH_ADD', 'FINISH_ADD_FOLDER',
                'FINISH_ADD_ALREADY_IN_DB', 'FINISH_ALREADY_IN_QUEUE',
                'FINISH_INVALID_MODE', 'FINISH_NOT_FIND_IN_LIBRARY',
                'FINISH_NOT_FIND_LIBRARY', 'FINISH_REFRESH',
                'FINISH_SCANNING', 'FINISH_SHYNI', 'FINISH_SHYNI_FAILED',
                'FINISH_TIMEOVER',
            }
            if status not in allowed_status:
                P.logger.warning(
                    '스캔 완료 콜백 status 거부: callback_id=%s status=%r',
                    callback_id,
                    status,
                )
                return jsonify({'ret': 'success', 'msg': 'invalid status ignored'})
            item_id = callback_id.split('_')[-1] if callback_id else ''
            db_item = ModelFPItem.get_by_id(item_id) if item_id.isdigit() else None
            if db_item is None:
                # 삭제됐거나 DB 복구로 사라진 항목의 늦은 콜백이다.
                # 반영할 대상이 없으므로 오류로 만들지 않고 로그만 남긴다.
                P.logger.warning(
                    '스캔 완료 콜백 대상 없음: callback_id=%s status=%s',
                    callback_id,
                    status,
                )
                return jsonify({'ret': 'success', 'msg': 'callback target not found'})
            db_item.status = status
            db_item.save()
            return jsonify({'ret':'success'})
        if sub == 'broadcast':
            return self.do_broadcast(req.args.get('gds_path'), req.args.get('scan_mode', 'ADD'))
    
    def do_broadcast(self, gds_path, scan_mode):
        return jsonify({
            'ret': 'warning',
            'msg': '방송하기는 디스코드 구드공-방송 채널을 이용해 주세요.',
        })

    def migration(self) -> None:
        """FP DB를 v8으로 마이그레이션하고 실제 스키마를 검증한다."""
        self._migration_ready = False
        self._migration_error = 'GDS Tool FP DB 초기화가 완료되지 않았습니다.'
        try:
            with F.app.app_context():
                database_url = F.app.config['SQLALCHEMY_BINDS'][P.package_name]
                database = make_url(database_url)
                if database.drivername.split('+', 1)[0] != 'sqlite':
                    raise RuntimeError(
                        f'지원하지 않는 GDS Tool DB 드라이버입니다: {database.drivername}'
                    )
                if not database.database or database.database == ':memory:':
                    raise RuntimeError(
                        'GDS Tool 마이그레이션에는 파일 기반 SQLite DB가 필요합니다.'
                    )

                db_path = Path(database.database).expanduser()
                if not db_path.is_absolute():
                    db_path = db_path.resolve()
                if not db_path.is_file():
                    raise FileNotFoundError(
                        'SQLAlchemy create_all 이후에도 GDS Tool DB 파일이 없습니다: '
                        f'{db_path}'
                    )

                # 이전 버전에서 생성된 백업도 마이그레이션 실패 전에 권한을 제한한다.
                try:
                    for backup_path in secure_fp_migration_backups(db_path):
                        P.logger.info(
                            'DB 마이그레이션 백업 접근 권한 제한: %s',
                            backup_path.name,
                        )
                except OSError:
                    P.logger.warning(
                        '기존 DB 마이그레이션 백업의 접근 권한 제한에 실패했습니다.',
                        exc_info=True,
                    )

                version_key = f'{self.name}_db_version'
                current_version = str(P.ModelSetting.get(version_key) or '').strip()
                supported_versions = {'1', '2', '3', '4', '5', '6', '7', '8'}
                if current_version not in supported_versions:
                    raise RuntimeError(
                        f'지원하지 않는 GDS Tool FP DB 버전입니다: {current_version!r}'
                    )

                version_changed = False
                migration_changes = []

                # v1~v3: fp_item.scan_mode 추가 후 v4로 승격한다.
                if current_version in ('1', '2', '3'):
                    with closing(sqlite3.connect(db_path, timeout=30)) as connection:
                        connection.execute('PRAGMA busy_timeout=30000')
                        tables = {
                            row[0] for row in connection.execute(
                                "SELECT name FROM sqlite_master WHERE type = 'table'"
                            )
                        }
                        if 'fp_item' not in tables:
                            raise RuntimeError('마이그레이션 대상 테이블 fp_item이 없습니다.')
                        columns = {
                            row[1] for row in connection.execute(
                                'PRAGMA table_info("fp_item")'
                            )
                        }
                        if 'scan_mode' not in columns:
                            with connection:
                                connection.execute(
                                    'ALTER TABLE "fp_item" ADD scan_mode VARCHAR'
                                )
                    current_version = '4'
                    version_changed = True

                # v4 -> v5: 기존 이벤트를 보존하면서 Dispatch 상태 컬럼과 인덱스를 추가한다.
                if current_version == '4':
                    for change in migrate_fp_v4_to_v5(db_path):
                        migration_changes.append(change)
                        P.logger.info('DB 마이그레이션: %s', change)
                    current_version = '5'
                    version_changed = True

                # v5 -> v6: 접수 실패 이벤트의 재시도 상태와 조회 인덱스를 추가한다.
                if current_version == '5':
                    for change in migrate_fp_v5_to_v6(db_path):
                        migration_changes.append(change)
                        P.logger.info('DB 마이그레이션: %s', change)
                    current_version = '6'
                    version_changed = True

                # v6 -> v7: 프로필 기반 Destination 구조와 실행 순서 스냅샷을 적용한다.
                # v7/v8 DB도 누락된 v7 구조가 있으면 멱등적으로 보완한다.
                if current_version in ('6', '7', '8'):
                    for change in migrate_fp_v6_to_v7(db_path):
                        migration_changes.append(change)
                        P.logger.info('DB 마이그레이션: %s', change)
                    if current_version == '6':
                        current_version = '7'
                        version_changed = True

                # v7 -> v8: 실행 이력 조회에 필요한 복합 인덱스를 별도 단계로 추가한다.
                if current_version in ('7', '8'):
                    for change in migrate_fp_v7_to_v8(db_path):
                        migration_changes.append(change)
                        P.logger.info('DB 마이그레이션: %s', change)
                    if current_version == '7':
                        current_version = '8'
                        version_changed = True

                # v7->v8 마이그레이션이 쓰기 잠금 아래 v7 구조를 이미 검사했으므로
                # 여기서는 최종 v8 인덱스만 다시 확인한다.
                validate_fp_v8_schema(db_path, validate_base_schema=False)
                if version_changed or migration_changes:
                    # 별도 SQLite 연결의 VACUUM을 위해 ORM 읽기 트랜잭션을 정리한다.
                    db.session.rollback()
                    vacuum_and_check_fp_database(db_path)

                # 모든 스키마·참조·무결성 검증이 끝난 뒤에만 버전을 확정한다.
                if version_changed:
                    version_setting = db.session.query(P.ModelSetting).filter_by(
                        key=version_key,
                    ).first()
                    if version_setting is None:
                        raise RuntimeError(
                            f'DB 버전 설정 항목이 없습니다: {version_key}'
                        )
                    version_setting.value = current_version
                    db.session.commit()

            # 전체 스키마와 DB 무결성 검증을 통과한 경우에만 중복 백업을 정리한다.
            try:
                for backup_path in cleanup_fp_migration_backups(db_path):
                    P.logger.info(
                        'DB 마이그레이션 중복 백업 정리: %s',
                        backup_path.name,
                    )
            except OSError:
                P.logger.warning(
                    'DB 마이그레이션 백업 정리에 실패했습니다.',
                    exc_info=True,
                )

            self._seed_split_rules()
            self._migration_ready = True
            self._migration_error = ''
            P.logger.info('GDS Tool FP DB v8 마이그레이션 및 무결성 검사 완료')
        except Exception as error:
            self._migration_ready = False
            self._migration_error = str(error)
            try:
                db.session.rollback()
            except Exception:
                P.logger.exception('GDS Tool FP DB 세션 롤백 실패')
            P.logger.exception('GDS Tool FP DB 마이그레이션 실패')
            raise RuntimeError(
                f'GDS Tool FP DB 마이그레이션 실패: {error}'
            ) from error

    def _seed_split_rules(self) -> None:
        """대상별 경로 규칙 채우기 (업데이트 후 최초 1회만, 저장형).

        비어 있는 대상별 키는 상위 기본값으로 채워 저장한다.
        Shyni는 Plex 설정값을 그대로 가져오고, Plex도 비어 있으면 분리 전에 쓰던
        공통 키(fp_ignore_rule/fp_change_rule) 값을 가져온다.
        채움은 fp_rule_split_seeded 마커가 없을 때만 일어나고, 실행 뒤에는 마커를
        남겨 다시 채우지 않는다 — 사용자가 규칙을 비워서 저장하면 빈 값이 그대로
        유지돼야 하기 때문이다.
        """
        try:
            if P.ModelSetting.get_bool(f'{self.name}_rule_split_seeded'):
                return
            for kind in ('ignore', 'change'):
                common_value = P.ModelSetting.get(f'{self.name}_{kind}_rule')
                plex_key = f'{self.name}_plex_{kind}_rule'
                plex_value = P.ModelSetting.get(plex_key)
                if (plex_value is None or str(plex_value).strip() == '') and common_value is not None and str(common_value).strip() != '':
                    P.ModelSetting.set(plex_key, common_value)
                    plex_value = common_value
                shyni_key = f'{self.name}_shyni_{kind}_rule'
                shyni_value = P.ModelSetting.get(shyni_key)
                if (shyni_value is None or str(shyni_value).strip() == '') and plex_value is not None and str(plex_value).strip() != '':
                    P.ModelSetting.set(shyni_key, plex_value)
            P.ModelSetting.set(f'{self.name}_rule_split_seeded', 'True')
        except Exception:
            P.logger.exception("대상별 경로 규칙 채움 오류")
