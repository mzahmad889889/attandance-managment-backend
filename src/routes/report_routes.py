from flask import Blueprint, request, jsonify, send_file
from flask_jwt_extended import jwt_required
from src.models.attendance_model import (
    AttendanceRecord, MISSED_CHECKOUT_HOURS, daily_totals, sum_hours, format_hours
)
from src.models.worker_model import Worker
from src.models.plant_model import Plant
from src.models.contractor_model import Contractor
from sqlalchemy import or_
from datetime import date, datetime, timedelta
import io, os
from src.apptime import now as app_now, today as app_today

report_bp = Blueprint('reports', __name__)

# Normal time for a month: 26 days x 8 hours. Anything above it is overtime.
MONTHLY_STANDARD_MINUTES = 26 * 8 * 60


def _monthly_overtime(total_minutes):
    """(minutes above the standard, overtime hours). 30 minutes or less is not counted;
    more than that is rounded up to the next whole hour."""
    excess_minutes = max(0, total_minutes - MONTHLY_STANDARD_MINUTES)
    overtime_hours = (excess_minutes + 59) // 60 if excess_minutes > 30 else 0
    return excess_minutes, overtime_hours


def _session_minutes(record, now):
    """Worked minutes of one session. A forgotten check-out counts as nothing until an
    admin sets the time, so it cannot build up false overtime."""
    start = record.checkin_at()
    if not start:
        return 0
    if not record.checkout_time and (now - start).total_seconds() > MISSED_CHECKOUT_HOURS * 3600:
        return 0
    record.calculate_hours(now)
    return round((record.total_hours or 0) * 60)


def _monthly_audit_rows(date_from, date_to, plant_id=None, contractor_id=None, shift=None):
    """One row per active worker. A session counts for the day it started, so one that
    crosses midnight at the end of a month is never counted in both months."""
    workers_query = Worker.query.filter_by(is_active=True)
    if plant_id:
        workers_query = workers_query.filter(Worker.plant_id == plant_id)
    if contractor_id:
        workers_query = workers_query.filter(Worker.contractor_id == contractor_id)
    workers = workers_query.order_by(Worker.contractor_id, Worker.name).all()
    if not workers:
        return []

    records_query = AttendanceRecord.query.filter(
        AttendanceRecord.worker_id.in_([w.id for w in workers]),
        AttendanceRecord.date >= date_from,
        AttendanceRecord.date <= date_to,
    )
    if shift:
        records_query = records_query.filter(AttendanceRecord.shift_type == shift)

    now = app_now()
    totals = {}
    # Hours are only worked out for the report; nothing here may be saved.
    with db.session.no_autoflush:
        for record in records_query.all():
            if not record.checkin_time:
                continue
            t = totals.setdefault(record.worker_id, {'days': set(), 'minutes': 0})
            t['days'].add(record.date)
            t['minutes'] += _session_minutes(record, now)

        rows = []
        for worker in workers:
            t = totals.get(worker.id, {'days': (), 'minutes': 0})
            excess_minutes, overtime_hours = _monthly_overtime(t['minutes'])
            rows.append({
                'worker_id': worker.id,
                'worker_code': worker.worker_code,
                'worker_name': worker.name,
                'plant_name': worker.plant.name if worker.plant else '',
                'contractor_name': worker.contractor.name if worker.contractor else '',
                'days_worked': len(t['days']),
                'total_worked_hours': round(t['minutes'] / 60, 2),
                'normal_hours': round(min(t['minutes'], MONTHLY_STANDARD_MINUTES) / 60, 2),
                'overtime_hours': overtime_hours,
                'overtime_excess_minutes': excess_minutes,
            })
    return rows


@report_bp.route('/export-excel', methods=['GET'])
@jwt_required()
def export_excel():
    """Export attendance to Excel using pandas + openpyxl."""
    try:
        import pandas as pd
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
    except ImportError:
        return jsonify({'error': 'pandas/openpyxl not installed'}), 503

    date_from_str = request.args.get('date_from')
    date_to_str = request.args.get('date_to')
    plant_id = request.args.get('plant_id', type=int)
    contractor_id = request.args.get('contractor_id', type=int)
    shift = request.args.get('shift')

    # Default: current month
    today = app_today()
    if date_from_str:
        try:
            date_from = date.fromisoformat(date_from_str)
        except ValueError:
            date_from = date(today.year, today.month, 1)
    else:
        date_from = date(today.year, today.month, 1)

    if date_to_str:
        try:
            date_to = date.fromisoformat(date_to_str)
        except ValueError:
            date_to = today
    else:
        date_to = today

    q = AttendanceRecord.query.join(Worker).filter(
        AttendanceRecord.date <= date_to,
        or_(AttendanceRecord.checkout_date.is_(None), AttendanceRecord.checkout_date >= date_from),
        Worker.is_active == True,
    )
    if plant_id:
        q = q.filter(Worker.plant_id == plant_id)
    if contractor_id:
        q = q.filter(Worker.contractor_id == contractor_id)
    if shift:
        q = q.filter(AttendanceRecord.shift_type == shift)

    records = q.order_by(AttendanceRecord.date, Worker.name, AttendanceRecord.id).all()

    rows = []
    entry_numbers = {}
    for r in records:
        w = r.worker
        key = (r.worker_id, r.date)
        entry_numbers[key] = entry_numbers.get(key, 0) + 1
        if r.checkin_time and (r.checkout_time or r.live_status == 'IN'):
            r.calculate_hours()
        rows.append({
            'Entry #': entry_numbers[key],
            'Worker Code': w.worker_code if w else '',
            'Name': w.name if w else '',
            'Plant': w.plant.name if w and w.plant else '',
            'Contractor': w.contractor.name if w and w.contractor else '',
            'Check In Date': r.date.isoformat() if r.date else '',
            'Check In Time': r.checkin_time.strftime('%H:%M') if r.checkin_time else '',
            'Check Out Date': r.checkout_date.isoformat() if r.checkout_date else (
                r.date.isoformat() if r.checkout_time and r.date else ''
            ),
            'Check Out Time': r.checkout_time.strftime('%H:%M') if r.checkout_time else '',
            'Working Hours': r.total_hours or 0,
            'Working Time': format_hours(r.total_hours),
            'Status': ('Still IN' if r.live_status == 'IN' else
                       'Missed check-out' if r.missed_checkout else 'Checked out'),
        })

    # Sessions are counted on the day they started, so a 19:00-02:00 session is that day's.
    day_rows = []
    worker_totals = {}
    for (worker_id, day), t in sorted(daily_totals(records).items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if day is None or not (date_from <= day <= date_to):
            continue
        w = next((r.worker for r in records if r.worker_id == worker_id), None)
        day_rows.append({
            'Date': day.isoformat(),
            'Worker Code': w.worker_code if w else '',
            'Name': w.name if w else '',
            'Plant': w.plant.name if w and w.plant else '',
            'Sessions': t['sessions'],
            'Total Hours': t['total_hours'],
            'Total Time': format_hours(t['total_hours']),
        })
        agg = worker_totals.setdefault(worker_id, {'worker': w, 'days': 0, 'hours': 0.0})
        agg['days'] += 1
        agg['hours'] += t['total_hours']

    worker_rows = [{
        'Worker Code': a['worker'].worker_code if a['worker'] else '',
        'Name': a['worker'].name if a['worker'] else '',
        'Plant': a['worker'].plant.name if a['worker'] and a['worker'].plant else '',
        'Days Worked': a['days'],
        'Total Hours': round(a['hours'], 2),
        'Total Time': format_hours(a['hours']),
    } for a in sorted(worker_totals.values(), key=lambda a: (a['worker'].name if a['worker'] else ''))]

    audit_columns = {
        'contractor_name': 'Contractor',
        'worker_code': 'Worker Code',
        'worker_name': 'Worker Name',
        'plant_name': 'Plant',
        'days_worked': 'Days Worked',
        'total_worked_hours': 'Total Worked Hours',
        'normal_hours': 'Normal Hours (208-hour limit)',
        'overtime_hours': 'Overtime Hours (rounded)',
        'overtime_excess_minutes': 'Overtime Minutes Above 208 Hours',
    }
    audit_rows = _monthly_audit_rows(
        date_from, date_to, plant_id=plant_id, contractor_id=contractor_id, shift=shift)

    sheets = [
        ('Daily Totals', pd.DataFrame(day_rows, columns=['Date', 'Worker Code', 'Name', 'Plant', 'Sessions', 'Total Hours', 'Total Time'])),
        ('Worker Totals', pd.DataFrame(worker_rows, columns=['Worker Code', 'Name', 'Plant', 'Days Worked', 'Total Hours', 'Total Time'])),
        ('Sessions', pd.DataFrame(rows, columns=['Entry #', 'Worker Code', 'Name', 'Plant', 'Contractor', 'Check In Date', 'Check In Time', 'Check Out Date', 'Check Out Time', 'Working Hours', 'Working Time', 'Status'])),
        ('Contractor Monthly', pd.DataFrame(audit_rows, columns=list(audit_columns)).rename(columns=audit_columns)),
    ]

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine='openpyxl') as writer:
        header_fill = PatternFill(start_color='F97316', end_color='F97316', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')
        for sheet_name, df in sheets:
            df.to_excel(writer, sheet_name=sheet_name, index=False)
            ws = writer.sheets[sheet_name]
            for col_idx, col_name in enumerate(df.columns, 1):
                cell = ws.cell(row=1, column=col_idx)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal='center')
                ws.column_dimensions[get_column_letter(col_idx)].width = max(16, min(34, len(col_name) + 3))

    buf.seek(0)
    filename = f'attendance_{date_from}_{date_to}.xlsx'
    return send_file(
        buf,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=filename
    )


@report_bp.route('/contractor-monthly', methods=['GET'])
@jwt_required()
def contractor_monthly():
    """Monthly audit: one row per active worker for the selected date range."""
    today = app_today()
    date_from_str = request.args.get('date_from')
    date_to_str = request.args.get('date_to')
    try:
        date_from = date.fromisoformat(date_from_str) if date_from_str else date(today.year, today.month, 1)
        date_to = date.fromisoformat(date_to_str) if date_to_str else today
    except ValueError:
        return jsonify({'error': 'Dates must use YYYY-MM-DD format.'}), 400
    if date_from > date_to:
        return jsonify({'error': 'From date cannot be later than To date.'}), 400

    return jsonify({
        'date_from': date_from.isoformat(),
        'date_to': date_to.isoformat(),
        'standard_hours': MONTHLY_STANDARD_MINUTES // 60,
        'workers': _monthly_audit_rows(
            date_from,
            date_to,
            plant_id=request.args.get('plant_id', type=int),
            contractor_id=request.args.get('contractor_id', type=int),
            shift=request.args.get('shift'),
        ),
    }), 200


@report_bp.route('/summary', methods=['GET'])
@jwt_required()
def summary():
    """Weekly and monthly summary stats."""
    today = app_today()
    week_start = today - timedelta(days=today.weekday())

    # Last 7 days chart data
    chart_data = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        records = AttendanceRecord.query.filter_by(date=d).all()
        present = len({r.worker_id for r in records if r.status in ('Present', 'Late')})
        total = Worker.query.filter_by(is_active=True).count()
        chart_data.append({
            'date': d.isoformat(),
            'day': d.strftime('%a'),
            'present': present,
            'absent': max(0, total - present),
        })

    # Plant breakdown
    plants = Plant.query.all()
    plant_data = []
    for p in plants:
        worker_ids = [w.id for w in p.workers if w.is_active]
        today_in = AttendanceRecord.query.filter(
            AttendanceRecord.worker_id.in_(worker_ids),
            AttendanceRecord.date == today,
            AttendanceRecord.live_status == 'IN'
        ).count() if worker_ids else 0
        plant_data.append({
            'plant': p.name,
            'total': len(worker_ids),
            'active_now': today_in,
            'capacity': p.capacity,
        })

    # Monthly overtime
    month_start = date(today.year, today.month, 1)
    monthly_records = AttendanceRecord.query.filter(
        AttendanceRecord.date >= month_start,
        AttendanceRecord.date <= today
    ).all()
    for record in monthly_records:
        if record.checkin_time and (record.checkout_time or record.live_status == 'IN'):
            record.calculate_hours()
    monthly_ot = sum(record.overtime_hours or 0 for record in monthly_records)
    monthly_hours = sum_hours(monthly_records)

    return jsonify({
        'chart_data': chart_data,
        'plant_breakdown': plant_data,
        'monthly_overtime_hours': round(float(monthly_ot), 2),
        'monthly_total_hours': round(float(monthly_hours), 2),
    }), 200


@report_bp.route('/worker/<int:worker_id>/history', methods=['GET'])
@jwt_required()
def worker_history(worker_id):
    """Fetch worker history. By default last 30 days; pass ?all=1 to fetch entire history.
    Optionally pass days=<n> to fetch last n days."""
    all_flag = request.args.get('all')
    days_param = request.args.get('days', type=int)

    if all_flag and all_flag.lower() in ('1','true','yes'):
        records = AttendanceRecord.query.filter(AttendanceRecord.worker_id == worker_id).order_by(AttendanceRecord.date.desc()).all()
    else:
        if days_param and days_param > 0:
            limit = app_today() - timedelta(days=days_param)
        else:
            limit = app_today() - timedelta(days=30)
        records = AttendanceRecord.query.filter(
            AttendanceRecord.worker_id == worker_id,
            AttendanceRecord.date >= limit
        ).order_by(AttendanceRecord.date.desc()).all()
    
    totals = daily_totals(records)
    return jsonify({
        'history': [r.to_dict() for r in records],
        'daily_totals': [
            {'date': day.isoformat(), 'sessions': t['sessions'], 'total_hours': t['total_hours']}
            for (_, day), t in sorted(totals.items(), key=lambda kv: kv[0][1], reverse=True) if day
        ],
        'total_hours': round(sum(t['total_hours'] for t in totals.values()), 2),
    }), 200


@report_bp.route('/worker/<int:worker_id>/export', methods=['GET'])
@jwt_required()
def export_worker_excel(worker_id):
    """Export 1 month history for a single worker to Excel."""
    try:
        import pandas as pd
    except ImportError:
        return jsonify({'error': 'pandas not installed'}), 503
        
    worker = Worker.query.get_or_404(worker_id)
    limit = app_today() - timedelta(days=30)
    records = AttendanceRecord.query.filter(
        AttendanceRecord.worker_id == worker_id,
        AttendanceRecord.date >= limit
    ).order_by(AttendanceRecord.date.asc(), AttendanceRecord.id.asc()).all()
    
    rows = []
    for idx, r in enumerate(records, start=1):
        if r.checkin_time and (r.checkout_time or r.live_status == 'IN'):
            r.calculate_hours()
        rows.append({
            'Entry #': idx,
            'Check In Date': r.date.isoformat(),
            'In': r.checkin_time.strftime('%H:%M') if r.checkin_time else '',
            'Check Out Date': r.checkout_date.isoformat() if r.checkout_date else (
                r.date.isoformat() if r.checkout_time and r.date else ''
            ),
            'Out': r.checkout_time.strftime('%H:%M') if r.checkout_time else '',
            'Working Hours': r.total_hours,
            'Working Time': format_hours(r.total_hours),
        })
    day_rows = [{
        'Date': day.isoformat(),
        'Sessions': t['sessions'],
        'Total Hours': t['total_hours'],
        'Total Time': format_hours(t['total_hours']),
    } for (_, day), t in sorted(daily_totals(records).items(), key=lambda kv: kv[0][1])]

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine='openpyxl') as writer:
        pd.DataFrame(day_rows, columns=['Date', 'Sessions', 'Total Hours', 'Total Time']).to_excel(
            writer, sheet_name='Daily Totals', index=False)
        pd.DataFrame(rows, columns=['Entry #', 'Check In Date', 'In', 'Check Out Date', 'Out', 'Working Hours', 'Working Time']).to_excel(
            writer, sheet_name='Sessions', index=False)

    buf.seek(0)
    return send_file(
        buf,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'History_{worker.worker_code}_{app_today()}.xlsx'
    )


# Local import needed for db
from src.extention import db
