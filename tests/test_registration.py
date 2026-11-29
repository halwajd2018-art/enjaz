"""Isolated registration workflow tests; no external email and no production database."""
import os
import re
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from fastapi import HTTPException
from fastapi.responses import Response

_ROOT=tempfile.TemporaryDirectory(prefix='enjaz-registration-')
os.environ['DATABASE_URL']='sqlite:///'+_ROOT.name+'/test.db'
os.environ['APP_ENV']='development'
os.environ['REGISTRATION_OTP_PEPPER']='unit-test-pepper-very-long-should-not-use-in-production'
os.environ['REGISTRATION_BASE_URL']='https://example.invalid'
from app import main as m  # noqa: E402: use throwaway SQLite before importing application

class RegistrationSecurityTests(unittest.TestCase):
    def setUp(self):
        m.Base.metadata.drop_all(m.engine)
        m.Base.metadata.create_all(m.engine)
        self.db=m.SessionLocal()
        self.general=m.Department(name='الإدارة العامة')
        self.team=m.Department(name='عمليات إنجاز')
        self.db.add_all([self.general,self.team])
        self.db.flush()
        self.db.add(m.OrganizationSetting(key='general_department_id',value=str(self.general.id)))
        self.director=m.User(full_name='Platform Director',email='director@example.invalid',
            password_hash=m.password_hasher.hash('StrongPass12345'),role='director',active=True)
        self.staff=m.User(full_name='Existing Employee',email='existing@example.invalid',
            password_hash=m.password_hasher.hash('StrongPass12345'),role='employee',
            department_id=self.team.id,active=True)
        self.db.add_all([self.director,self.staff]);self.db.commit()
        self.sent=[]
        self.enabled=patch.object(m,'registration_available',return_value=True)
        self.mailer=patch.object(m,'send_registration_email',side_effect=self.fake_send)
        self.enabled.start()
        self.mailer.start()
        self.client=SimpleNamespace(client=SimpleNamespace(host='203.0.113.15'))

    def tearDown(self):
        self.mailer.stop()
        self.enabled.stop()
        self.db.close()

    def fake_send(self,email,subject,body):
        self.sent.append((email,subject,body))

    def admin(self):
        return SimpleNamespace(user=self.director,user_id=self.director.id)

    def normal_user(self):
        return SimpleNamespace(user=self.staff,user_id=self.staff.id)

    def begin(self,email='new@example.invalid',name='New Enjaz User'):
        result=m.register_start(m.RegistrationStartBody(full_name=name,email=email),
                                request=self.client,db=self.db)
        self.assertTrue(result['ok'])
        return re.search(r'\b[0-9]{6}\b',self.sent[-1][2]).group()

    def verify(self,code,email='new@example.invalid'):
        return m.register_verify(m.RegistrationVerifyBody(email=email,code=code),db=self.db)

    def approved(self,role='employee',department_id=None):
        otp=self.begin()
        self.verify(otp)
        req=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='new@example.invalid'))
        result=m.approve_registration(req.id,m.RegistrationApprovalBody(
            role=role,department_id=self.team.id if department_id is None else department_id),
            db=self.db,s=self.admin())
        return req,result

    def activation_token(self):
        body=self.sent[-1][2]
        match=re.search(r'#activate=([A-Za-z0-9_-]+)',body)
        self.assertIsNotNone(match)
        return match.group(1)

    def test_registration_is_disabled_until_mail_and_pepper_are_configured(self):
        with patch.object(m,'registration_available',return_value=False):
            self.assertFalse(m.registration_config()['registration_enabled'])
            with self.assertRaises(HTTPException) as e:
                self.begin()
            self.assertEqual(e.exception.status_code,503)
            self.assertEqual(self.db.scalar(m.select(m.func.count(m.RegistrationRequest.id))),0)

    def test_existing_accounts_and_closed_requests_cannot_bypass_otp_request_limits(self):
        # The public response is deliberately generic for already-existing accounts,
        # but repeat POSTs must not allow unlimited database queries.
        for _ in range(3):
            response=m.register_start(m.RegistrationStartBody(
                full_name='Existing Employee',email=self.staff.email),
                request=self.client,db=self.db)
            self.assertTrue(response['ok'])
        self.assertEqual(len(self.sent),0)
        with self.assertRaises(HTTPException) as blocked:
            m.register_start(m.RegistrationStartBody(
                full_name='Existing Employee',email=self.staff.email),
                request=self.client,db=self.db)
        self.assertEqual(blocked.exception.status_code,429)
        with self.assertRaises(HTTPException) as blocked:
            m.register_resend(m.RegistrationEmailBody(email=self.staff.email),
                request=self.client,db=self.db)
        self.assertEqual(blocked.exception.status_code,429)
        self.assertEqual(self.db.scalar(m.select(m.func.count(m.RegistrationSendAttempt.id))),3)

    def test_client_rate_limit_is_bounded_across_distinct_email_addresses(self):
        for i in range(20):
            result=m.register_start(m.RegistrationStartBody(
                full_name='Load Test Employee',email=f'tester{i}@example.invalid'),
                request=self.client,db=self.db)
            self.assertTrue(result['ok'])
        self.assertEqual(len(self.sent),20)
        with self.assertRaises(HTTPException) as denied:
            m.register_start(m.RegistrationStartBody(
                full_name='Load Test Employee',email='extra@example.invalid'),
                request=self.client,db=self.db)
        self.assertEqual(denied.exception.status_code,429)
        self.assertEqual(len(self.sent),20)
        self.assertEqual(self.db.scalar(m.select(m.func.count(m.RegistrationSendAttempt.id))),20)

    def test_edge_client_identity_ignores_spoofed_forwarded_for(self):
        from starlette.requests import Request
        def r(headers,peer='192.0.2.8'):
            raw=[(k.lower().encode(),v.encode()) for k,v in headers.items()]
            return Request({'type':'http','method':'POST','path':'/api/registration/start',
                'raw_path':b'/api/registration/start','headers':raw,
                'query_string':b'','client':(peer,12345),
                'server':('example.invalid',443),'scheme':'https'})
        ordinary=r({'x-forwarded-for':'1.2.3.4'})
        injected=r({'x-forwarded-for':'5.6.7.8'})
        with patch.dict(os.environ,{'REGISTRATION_TRUST_RAILWAY_EDGE':'false'}):
            self.assertEqual(m.reg_client_fingerprint(ordinary),
                             m.reg_client_fingerprint(injected))
            self.assertEqual(m.reg_client_fingerprint(r({'x-real-ip':'8.8.8.8'})),
                             m.reg_client_fingerprint(ordinary))
        with patch.dict(os.environ,{'REGISTRATION_TRUST_RAILWAY_EDGE':'true'}):
            self.assertEqual(m.reg_client_fingerprint(r({
                'x-real-ip':'198.51.100.27','x-forwarded-for':'1.2.3.4'})),
                m.reg_client_fingerprint(r({'x-real-ip':'198.51.100.27',
                                            'x-forwarded-for':'9.8.7.6'})))
            self.assertNotEqual(m.reg_client_fingerprint(r({'x-real-ip':'198.51.100.27'})),
                                m.reg_client_fingerprint(r({'x-real-ip':'198.51.100.28'})))
            self.assertEqual(m.reg_client_fingerprint(r({'x-real-ip':'not-an-ip'})),
                             m.reg_client_fingerprint(ordinary))
            self.assertEqual(m.reg_client_fingerprint(r({'x-real-ip':'1.1.1.1,2.2.2.2'})),
                             m.reg_client_fingerprint(ordinary))

    def test_otp_required_and_no_account_created_preapproval(self):
        code=self.begin()
        req=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='new@example.invalid'))
        self.assertEqual(req.status,'otp_pending')
        self.assertIsNone(self.db.scalar(m.select(m.User).where(
            m.User.email=='new@example.invalid')))
        self.assertEqual(m.admin_registrations(db=self.db,s=self.admin())['pending'],0)
        response=self.verify(code)
        self.assertEqual(response['status'],'awaiting_approval')
        self.assertEqual(m.admin_registrations(db=self.db,s=self.admin())['pending'],1)
        self.assertIsNone(req.otp_digest)
        with self.assertRaises(HTTPException):
            self.verify(code)

    def test_wrong_code_five_attempts_locked_and_timed_expiry(self):
        code=self.begin()
        wrong='000000' if code!='000000' else '999999'
        for _ in range(5):
            with self.assertRaises(HTTPException) as err:
                self.verify(wrong)
            self.assertEqual(err.exception.status_code,400)
        with self.assertRaises(HTTPException) as err:
            self.verify(code)
        self.assertEqual(err.exception.status_code,429)
        req=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='new@example.invalid'))
        req.otp_expires_at=m.NOW()-m.timedelta(minutes=1)
        self.db.commit()
        with self.assertRaises(HTTPException) as err:
            self.verify(code)
        self.assertEqual(err.exception.status_code,400)

    def test_resend_limit_and_cooldown(self):
        self.begin()
        with self.assertRaises(HTTPException) as err:
            m.register_resend(m.RegistrationEmailBody(email='new@example.invalid'),
                              request=self.client,db=self.db)
        self.assertEqual(err.exception.status_code,429)
        req=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='new@example.invalid'))
        for _ in range(2):
            req.last_sent_at=m.NOW()-m.timedelta(minutes=2)
            self.db.commit()
            m.register_resend(m.RegistrationEmailBody(email=req.email),request=self.client,db=self.db)
        req.last_sent_at=m.NOW()-m.timedelta(minutes=2);self.db.commit()
        with self.assertRaises(HTTPException) as err:
            m.register_resend(m.RegistrationEmailBody(email=req.email),request=self.client,db=self.db)
        self.assertEqual(err.exception.status_code,429)
        self.assertEqual(len(self.sent),3)

    def test_director_only_diagnosis_identifies_existing_pending_and_verified_without_otp(self):
        email='new@example.invalid'
        with self.assertRaises(HTTPException) as e:
            m.diagnose_registration(m.RegistrationEmailBody(email=email),
                                    db=self.db,s=self.normal_user())
        self.assertEqual(e.exception.status_code,403)
        missing=m.diagnose_registration(m.RegistrationEmailBody(email=email),
                                        db=self.db,s=self.admin())
        self.assertEqual(missing['state'],'not_found')
        existing=m.diagnose_registration(m.RegistrationEmailBody(
            email='existing@example.invalid'),db=self.db,s=self.admin())
        self.assertEqual(existing['state'],'existing_account')
        self.assertTrue(existing['active'])
        code=self.begin(email)
        pending=m.diagnose_registration(m.RegistrationEmailBody(email=email),
                                        db=self.db,s=self.admin())
        self.assertEqual(pending['state'],'registration_request')
        self.assertEqual(pending['status'],'otp_pending')
        self.assertIsNotNone(pending['last_sent_at'])
        self.assertNotIn(code,str(pending))
        self.verify(code,email)
        verified=m.diagnose_registration(m.RegistrationEmailBody(email=email),
                                         db=self.db,s=self.admin())
        self.assertEqual(verified['status'],'awaiting_approval')
        self.assertNotIn(code,str(verified))
        self.assertIsNone(verified['otp_expires_at'])

    def test_existing_account_cannot_request_new_user(self):
        before=len(self.sent)
        result=m.register_start(m.RegistrationStartBody(full_name='Fake Entry',
            email='existing@example.invalid'),request=self.client,db=self.db)
        self.assertTrue(result['ok'])
        self.assertEqual(len(self.sent),before)
        self.assertIsNone(self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='existing@example.invalid')))

    def test_manager_only_review_and_reject(self):
        code=self.begin();self.verify(code)
        request=m.admin_registrations(db=self.db,s=self.admin())['items'][0]
        with self.assertRaises(HTTPException) as forbidden:
            m.admin_registrations(db=self.db,s=self.normal_user())
        self.assertEqual(forbidden.exception.status_code,403)
        with self.assertRaises(HTTPException) as forbidden:
            m.approve_registration(request['id'],m.RegistrationApprovalBody(
                role='employee',department_id=self.team.id),db=self.db,s=self.normal_user())
        self.assertEqual(forbidden.exception.status_code,403)
        response=m.reject_registration(request['id'],m.RegistrationRejectionBody(
            reason='بيانات الموظف لم يتم التأكد منها'),db=self.db,s=self.admin())
        self.assertEqual(response['status'],'rejected')
        self.assertEqual(m.admin_registrations(db=self.db,s=self.admin())['pending'],0)
        with self.assertRaises(HTTPException):
            m.approve_registration(request['id'],m.RegistrationApprovalBody(
                role='employee',department_id=self.team.id),db=self.db,s=self.admin())

    def test_approval_creates_inactive_user_and_one_time_activation(self):
        req,result=self.approved()
        self.assertEqual(result['status'],'approved')
        user=self.db.get(m.User,result['user_id'])
        self.assertFalse(user.active)
        self.assertEqual(user.role,'employee')
        self.assertEqual(user.department_id,self.team.id)
        with self.assertRaises(HTTPException) as err:
            m.login(m.LoginBody(email=user.email,password='some-secret'),
                response=Response(),db=self.db)
        self.assertEqual(err.exception.status_code,401)
        token=self.activation_token()
        completed=m.activate_registration(m.RegistrationActivationBody(
            token=token,password='NewPrivatePassword2026!'),db=self.db)
        self.assertEqual(completed['status'],'active')
        self.assertTrue(user.active)
        self.assertTrue(m.password_hasher.verify(user.password_hash,'NewPrivatePassword2026!'))
        self.assertIsNone(req.activation_digest)
        with self.assertRaises(HTTPException):
            m.activate_registration(m.RegistrationActivationBody(
                token=token,password='AnotherLongPass12345'),db=self.db)

    def test_activation_expiry_and_manager_resend(self):
        req,result=self.approved()
        old_token=self.activation_token()
        req.activation_expires_at=m.NOW()-m.timedelta(hours=1)
        self.db.commit()
        with self.assertRaises(HTTPException) as err:
            m.activate_registration(m.RegistrationActivationBody(
                token=old_token,password='VeryLongPassword1234'),db=self.db)
        self.assertEqual(err.exception.status_code,400)
        response=m.resend_registration_activation(req.id,db=self.db,s=self.admin())
        self.assertTrue(response['ok'])
        token=self.activation_token()
        self.assertNotEqual(token,old_token)
        with self.assertRaises(HTTPException):
            m.activate_registration(m.RegistrationActivationBody(
                token=old_token,password='VeryLongPassword1234'),db=self.db)
        self.assertEqual(m.activate_registration(m.RegistrationActivationBody(
            token=token,password='VeryLongPassword1234'),db=self.db)['status'],'active')

    def test_reject_director_and_invalid_department(self):
        code=self.begin();self.verify(code)
        req=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='new@example.invalid'))
        for role,department in [('director',self.team.id),
                                ('head',self.general.id),
                                ('employee',999999),('advisor',self.team.id)]:
            with self.assertRaises(HTTPException):
                m.approve_registration(req.id,m.RegistrationApprovalBody(
                    role=role,department_id=department),db=self.db,s=self.admin())
        self.assertIsNone(self.db.scalar(m.select(m.User).where(
            m.User.email==req.email)))

    def test_only_one_head_per_department(self):
        self.approved(role='head')
        otp=self.begin('second@example.invalid','Second Team Member')
        self.verify(otp,'second@example.invalid')
        req=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='second@example.invalid'))
        with self.assertRaises(HTTPException) as err:
            m.approve_registration(req.id,m.RegistrationApprovalBody(
                role='head',department_id=self.team.id),db=self.db,s=self.admin())
        self.assertEqual(err.exception.status_code,409)

    def test_sector_advisor_has_no_department(self):
        code=self.begin();self.verify(code)
        req=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='new@example.invalid'))
        result=m.approve_registration(req.id,m.RegistrationApprovalBody(
            role='advisor',department_id=None),db=self.db,s=self.admin())
        user=self.db.get(m.User,result['user_id'])
        self.assertEqual(user.role,'advisor')
        self.assertIsNone(user.department_id)
        self.assertFalse(user.active)

    def test_email_delivery_probe_is_director_only_and_cannot_open_registration(self):
        self.assertFalse(m.registration_mail_ready())
        self.assertEqual(len(self.sent),0)
        with self.assertRaises(HTTPException) as forbidden:
            m.test_registration_email(request=self.client,db=self.db,s=self.normal_user())
        self.assertEqual(forbidden.exception.status_code,403)
        with self.assertRaises(HTTPException) as unavailable:
            m.test_registration_email(request=self.client,db=self.db,s=self.admin())
        self.assertEqual(unavailable.exception.status_code,503)
        with patch.object(m,'registration_mail_ready',return_value=True):
            result=m.test_registration_email(request=self.client,db=self.db,s=self.admin())
        self.assertTrue(result['ok'])
        self.assertEqual(self.sent[-1][0],self.director.email)
        self.assertNotIn('otp',self.sent[-1][2].lower())
        self.assertIsNone(self.db.scalar(m.select(m.RegistrationRequest.id).limit(1)))
        self.assertEqual(m.reg_hmac('static'),m.reg_hmac('static'))

    def test_email_delivery_probe_rate_limit(self):
        with patch.object(m,'registration_mail_ready',return_value=True):
            for _ in range(3):
                self.assertTrue(m.test_registration_email(
                    request=self.client,db=self.db,s=self.admin())['ok'])
            with self.assertRaises(HTTPException) as limit:
                m.test_registration_email(request=self.client,db=self.db,s=self.admin())
            self.assertEqual(limit.exception.status_code,429)
        self.assertEqual(len(self.sent),3)

    def test_all_registration_admin_routes_reject_employee_head_and_advisor(self):
        code=self.begin()
        self.verify(code)
        reg=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='new@example.invalid'))
        extras=[]
        for role in ('head','advisor'):
            person=m.User(full_name=f'Unprivileged {role}',email=f'{role}@example.invalid',
                password_hash=m.password_hasher.hash('StrongPass12345'),
                role=role,active=True,
                department_id=self.team.id if role=='head' else None)
            self.db.add(person)
            extras.append(person)
        self.db.commit()
        for person in (self.staff,*extras):
            ses=SimpleNamespace(user=person,user_id=person.id)
            actions={
                'list':lambda: m.admin_registrations(db=self.db,s=ses),
                'count':lambda: m.admin_registrations_count(db=self.db,s=ses),
                'diagnose':lambda: m.diagnose_registration(
                    m.RegistrationEmailBody(email='new@example.invalid'),
                    db=self.db,s=ses),
                'test-mail':lambda: m.test_registration_email(
                    request=self.client,db=self.db,s=ses),
                'approve':lambda: m.approve_registration(
                    reg.id,m.RegistrationApprovalBody(role='employee',
                      department_id=self.team.id),db=self.db,s=ses),
                'reject':lambda: m.reject_registration(
                    reg.id,m.RegistrationRejectionBody(reason='رفض مبرر إداري'),
                    db=self.db,s=ses),
                'resend-activation':lambda: m.resend_registration_activation(
                    reg.id,db=self.db,s=ses),
            }
            for name,action in actions.items():
                with self.subTest(role=person.role,endpoint=name):
                    with self.assertRaises(HTTPException) as denied:
                        action()
                    self.assertEqual(denied.exception.status_code,403)
        self.assertEqual(reg.status,'awaiting_approval')
        self.assertIsNone(reg.user_id)

    def test_director_permissions_require_cookie_and_csrf_token(self):
        import hashlib
        from starlette.requests import Request
        token='b'*64
        csrf='registration-integration-csrf-value'
        self.db.add(m.AuthSession(
            user_id=self.director.id,
            secret_hash=hashlib.sha256(token.encode()).hexdigest(),
            csrf=csrf,expires_at=m.NOW()+m.timedelta(minutes=15)))
        self.db.commit()

        def request(raw_token=None,csrf_token=None,method='POST'):
            path='/api/registrations/diagnose'
            headers=[]
            if raw_token is not None:
                headers.append((b'cookie',(m.COOKIE_NAME+'='+raw_token).encode()))
            if csrf_token is not None:
                headers.append((b'x-csrf-token',csrf_token.encode()))
            return Request({'type':'http','method':method,'path':path,
                            'raw_path':path.encode(),'headers':headers,
                            'query_string':b'','client':('203.0.113.15',54321),
                            'scheme':'https','server':('example.invalid',443)})

        for bad_request,expected in (
            (request(),401),
            (request('a'*64,csrf),401),
            (request(token),403),
            (request(token,'invalid-token'),403),
        ):
            with self.subTest(expected=expected):
                with self.assertRaises(HTTPException) as denied:
                    m.require_login(bad_request,db=self.db)
                self.assertEqual(denied.exception.status_code,expected)
        with self.assertRaises(HTTPException) as forced_password_change:
            m.require_login(request(token,csrf),db=self.db)
        self.assertEqual(forced_password_change.exception.status_code,403)
        self.director.must_change_password=False
        self.db.commit()
        session=m.require_login(request(token,csrf),db=self.db)
        self.assertEqual(session.user.id,self.director.id)
        self.assertEqual(m.admin_registrations_count(db=self.db,s=session)['pending'],0)

    def test_newly_activated_employee_scope_and_task_authorization(self):
        _,result=self.approved()
        token=self.activation_token()
        password='NewPrivatePassword2026!'
        m.activate_registration(m.RegistrationActivationBody(token=token,
                             password=password),db=self.db)
        employee=self.db.get(m.User,result['user_id'])
        self.assertEqual(employee.role,'employee')
        self.assertEqual(employee.department_id,self.team.id)
        self.assertEqual(m.login(m.LoginBody(email=employee.email,password=password),
                                 response=Response(),db=self.db)['user']['role'],'employee')
        ses=SimpleNamespace(user=employee,user_id=employee.id)
        visible=m.users(db=self.db,s=ses)
        self.assertEqual([x['id'] for x in visible],[employee.id])
        assignment=m.TaskCreate(title='Security scope task',description='isolated',
            department_id=self.team.id,assigned_to=self.staff.id,
            due_date=m.date.today(),steps=[m.StepIn(title='Finish',weight=100)])
        m.create_task(assignment,db=self.db,s=self.admin())
        self.assertEqual(m.tasks(db=self.db,s=ses),[])
        with self.assertRaises(HTTPException) as denied:
            m.create_task(assignment,db=self.db,s=ses)
        self.assertEqual(denied.exception.status_code,403)
        with self.assertRaises(HTTPException) as denied:
            m.admin_registrations(db=self.db,s=ses)
        self.assertEqual(denied.exception.status_code,403)

    def test_newly_activated_head_is_limited_to_his_department(self):
        _,result=self.approved(role='head')
        m.activate_registration(m.RegistrationActivationBody(
            token=self.activation_token(),password='HeadPassword2026!'),db=self.db)
        head=self.db.get(m.User,result['user_id'])
        ses=SimpleNamespace(user=head,user_id=head.id)
        other_team=m.Department(name='Another department')
        self.db.add(other_team);self.db.flush()
        outsider=m.User(full_name='Outside employee',email='outside@example.invalid',
            role='employee',department_id=other_team.id,active=True,
            password_hash=m.password_hasher.hash('StrongPass12345'))
        self.db.add(outsider);self.db.commit()
        own=m.TaskCreate(title='Within own department',department_id=self.team.id,
            assigned_to=self.staff.id,due_date=m.date.today(),
            steps=[m.StepIn(title='Complete own work',weight=100)])
        outside=m.TaskCreate(title='Outside department work',department_id=other_team.id,
            assigned_to=outsider.id,due_date=m.date.today(),
            steps=[m.StepIn(title='Complete outside work',weight=100)])
        m.create_task(outside,db=self.db,s=self.admin())
        self.assertEqual(m.tasks(db=self.db,s=ses),[])
        with self.assertRaises(HTTPException) as denied:
            m.create_task(outside,db=self.db,s=ses)
        self.assertEqual(denied.exception.status_code,403)
        m.create_task(own,db=self.db,s=ses)
        self.assertEqual(len(m.tasks(db=self.db,s=ses)),1)
        self.assertNotIn(outsider.id,[u['id'] for u in m.users(db=self.db,s=ses)])
        with self.assertRaises(HTTPException) as denied:
            m.admin_registrations(db=self.db,s=ses)
        self.assertEqual(denied.exception.status_code,403)

    def test_new_advisor_cannot_grant_accounts_or_approve_registration(self):
        code=self.begin();self.verify(code)
        reg=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='new@example.invalid'))
        result=m.approve_registration(reg.id,m.RegistrationApprovalBody(
            role='advisor',department_id=None),db=self.db,s=self.admin())
        m.activate_registration(m.RegistrationActivationBody(
            token=self.activation_token(),password='AdvisorPassword2026!'),db=self.db)
        advisor=self.db.get(m.User,result['user_id'])
        self.assertIsNone(advisor.department_id)
        ses=SimpleNamespace(user=advisor,user_id=advisor.id)
        with self.assertRaises(HTTPException) as denied:
            m.create_user(m.UserCreate(full_name='Unauthorized New',
                email='newaccount@example.invalid',role='employee',
                department_id=self.team.id,temporary_password='NewPassword12345'),
                db=self.db,s=ses)
        self.assertEqual(denied.exception.status_code,403)
        with self.assertRaises(HTTPException) as denied:
            m.admin_registrations(db=self.db,s=ses)
        self.assertEqual(denied.exception.status_code,403)

    def test_mail_failure_leaves_account_inactive_for_resend(self):
        code=self.begin();self.verify(code)
        req=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='new@example.invalid'))
        with patch.object(m,'send_registration_email',side_effect=RuntimeError('SMTP offline')):
            with self.assertRaises(HTTPException) as err:
                m.approve_registration(req.id,m.RegistrationApprovalBody(
                    role='employee',department_id=self.team.id),db=self.db,s=self.admin())
        self.assertEqual(err.exception.status_code,503)
        self.assertEqual(req.status,'approved')
        user=self.db.get(m.User,req.user_id)
        self.assertFalse(user.active)
        # Resend is throttled even if the previous SMTP delivery failed.
        with self.assertRaises(HTTPException) as cooldown:
            m.resend_registration_activation(req.id,db=self.db,s=self.admin())
        self.assertEqual(cooldown.exception.status_code,429)
        # Simulate time passing beyond the one-minute cooldown.
        req.activation_expires_at=m.NOW()+m.REGISTRATION_ACTIVATION_TTL-m.timedelta(seconds=70)
        self.db.commit()
        self.assertTrue(m.resend_registration_activation(req.id,db=self.db,s=self.admin())['ok'])
        self.assertIsNotNone(self.activation_token())

    def test_failed_otp_delivery_not_verified(self):
        with patch.object(m,'send_registration_email',side_effect=RuntimeError('SMTP unavailable')):
            with self.assertRaises(HTTPException) as err:
                self.begin()
        self.assertEqual(err.exception.status_code,503)
        req=self.db.scalar(m.select(m.RegistrationRequest).where(
            m.RegistrationRequest.email=='new@example.invalid'))
        self.assertEqual(req.status,'otp_pending')
        self.assertIsNone(req.email_verified_at)

if __name__=='__main__':
    unittest.main()
