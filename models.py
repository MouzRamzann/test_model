
import logging
import json
import uuid
from datetime import datetime
from urllib.parse import urlencode

import stripe
from django.conf import settings
from django.contrib.postgres.fields import JSONField
from django.contrib.admin.models import LogEntry, CHANGE, ContentType
from django.db import models
from django.db.models.signals import pre_save
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.template.loader import render_to_string
from djmoney.models.fields import MoneyField
from subdomains.utils import urljoin
from model_utils.fields import StatusField
from model_utils.choices import Choices

from core.customer.emailer import send_invoice_to_customer
from core.customer.subscriptions.models import CustomerAutoBilling
from core.customer.models import Customer, Order, CustomerPaymentMethod, Referral
from core.customer.utils import get_stripe_api_key
from core.utils import slack_utils
from core.utils.admin_utils import get_admin_change_url
from core.vendor.hubspot.client import APIClient
from core.vendor.gohighlevel.client import APIClientV2 as GHLAPIClient
from core.vendor.bill import constans
from core.vendor.bill.client import BillAPIClient
from core.invoice.utils import render_invoice_as_pdf, get_invoice_context, get_invoice_extra_context
from core.invoice.celery_tasks import create_relevant_hubspot_deals_task
from core.utils.user_utils import get_current_user_from_stack
from core.contrib.mailers import BaseMailer

logger = logging.getLogger(__name__)


class InvoiceQuerySet(models.QuerySet):
    def pending(self):
        return self.filter(status=Invoice.PENDING)

    def paid(self):
        return self.filter(status=Invoice.PAID)

    def error(self):
        return self.filter(status=Invoice.ERROR)

    def canceled(self):
        return self.filter(status=Invoice.CANCELED)

    def for_customer(self, customer, invoice_type: str = None):
        invoices = self.filter(
            models.Q(order__customer=customer) | models.Q(customer=customer)
        ).exclude(
            ~models.Q(status=Invoice.PAID),
            should_hide_unpaid_invoice=True
        )
        if invoice_type:
            invoices = invoices.filter(type=invoice_type)
        return invoices

    def skip_one_dollar_invoice(self):
        return self.exclude(
            status__in=[Invoice.FAILED, Invoice.PENDING],
            is_validation_charge=True
        )


class Invoice(models.Model):
    PENDING = 'PENDING'
    PAID = 'PAID'
    ERROR = 'ERROR'
    CANCELED = 'CANCELED'
    REJECTED = 'REJECTED'
    FAILED = 'FAILED'
    SCHEDULED = 'SCHEDULED'
    REFUNDED = 'REFUNDED'
    ADMIN = 'ADMIN'
    API = 'API'
    EARLY_SUBSCRIPTION = 'EARLY_SUBSCRIPTION'

    INVOICE_STATUS_CHOICES = (
        (PENDING, 'Pending'),
        (PAID, 'Paid'),
        (ERROR, 'Error'),
        (CANCELED, 'Canceled'),
        (REJECTED, 'Rejected'),
        (FAILED, 'Failed'),
        (SCHEDULED, 'Scheduled'),
        (REFUNDED, 'Refunded')
    )
    INVOICE_SOURCE = (
        ('ADMIN', ADMIN),
        ('API', API),
        ('SCHEDULED', SCHEDULED),
        ('EARLY_SUBSCRIPTION', EARLY_SUBSCRIPTION)
    )
    PAID_VIA_CREDITS = 'CREDITS'
    PAID_VIA_STRIPE = 'STRIPE'
    PAID_VIA_BILL = 'BILL'
    PAID_VIA_HYPERDRIVE = 'HYPERDRIVE'
    PAID_VIA_CHOICES = (
        (PAID_VIA_CREDITS, 'Credits'),
        (PAID_VIA_STRIPE, 'Stripe'),
        (PAID_VIA_BILL, 'Bill'),
        (PAID_VIA_HYPERDRIVE, 'Hyperdrive')
    )
    FREQ_MONTHLY = 'monthly'
    FREQ_QUARTERLY = 'quarterly'
    FREQ_ANNUALLY = 'annually'
    FREQ_CHOICES = (
        (FREQ_MONTHLY, 'Monthly'),
        (FREQ_QUARTERLY, 'Quarterly'),
        (FREQ_ANNUALLY, 'Annually')
    )

    BUSINESS_LINES = {'seo': 'SEO', 'paid_media': 'Paid Media', 'cro': 'CRO', 'web_dev': 'Web Development'}
    TYPE = Choices(
        'order',
        'customer_plan',
        'ai_quota_top_up',
        'premium_ai_quota_top_up',
        'credits',
        'addon',
        'universal_quota_top_up',
        'universal_credits',
        'hyperdrive_credits',
    )

    DAILY = 1
    DAYS_2 = 2
    DAYS_3 = 3

    EMAIL_FREQUENCY_CHOICES = (
        (DAILY, 'Every day'),
        (DAYS_2, 'Every 2 Days'),
        (DAYS_3, 'Every 3 Days')
    )
    REFUND_REASON_CHOICES = (
        ("Technical Issues and Software Bugs", "Technical Issues and Software Bugs"),
        ("Product dissatisfaction: Pricing", "Pricing"),
        ("Product dissatisfaction: Security and Privacy Concerns", "Security and Privacy Concerns"),
        ("Product dissatisfaction: Integration and Compatibility Issues", "Integration and Compatibility Issues"),
        ("Product dissatisfaction: Contractual or Policy Disputes", "Contractual or Policy Disputes"),
        ("Billing and Payment Issues", "Billing and Payment Issues"),
        ("Accidental Purchases", "Accidental Purchases"),
        ("Poor Customer Support", "Poor Customer Support"),
        ("Unwillingness to continue", "Unwillingness to continue"),
        ("Moving payments between cards", "Moving payments between cards"),
    )

    type = StatusField(choices_name='TYPE', default=TYPE.order, db_index=True)
    amount = MoneyField(max_digits=10, decimal_places=2, default_currency='USD')
    # tax = MoneyField(max_digits=10, decimal_places=2, default_currency='USD', default=0)
    status = models.CharField(max_length=32, choices=INVOICE_STATUS_CHOICES, default='PENDING')
    extra_information = models.TextField(null=True, blank=True)
    should_hide_unpaid_invoice = models.BooleanField(
        default=False,
        null=True,
        blank=True,
        help_text='Hides unpaid invoice from dashboard.'
    )

    customer = models.ForeignKey(Customer, related_name='invoices', on_delete=models.CASCADE, blank=True, null=True)
    order = models.ForeignKey(Order, related_name='invoices', on_delete=models.SET_NULL, blank=True, null=True)
    plan = models.ForeignKey('payment.Plan', related_name='invoices', on_delete=models.SET_NULL, blank=True, null=True)
    is_validation_charge = models.BooleanField(default=False, null=True, blank=True)

    payment_method = models.ForeignKey(
        CustomerPaymentMethod, related_name='invoices', on_delete=models.SET_NULL, blank=True, null=True
    )

    payment_frequency = models.CharField(choices=FREQ_CHOICES, default=FREQ_MONTHLY, max_length=32, null=True)

    customer_auto_billing = models.ForeignKey(
        CustomerAutoBilling, related_name='invoices', on_delete=models.SET_NULL, blank=True, null=True
    )
    referral = models.ForeignKey(Referral, related_name='invoices', on_delete=models.SET_NULL, blank=True, null=True)

    amount_seo = MoneyField(max_digits=10, decimal_places=2, default_currency='USD', default=None, blank=True, null=True) # noqa
    amount_paid_media = MoneyField(max_digits=10, decimal_places=2, default_currency='USD', default=None, blank=True, null=True) # noqa
    amount_cro = MoneyField(max_digits=10, decimal_places=2, default_currency='USD', default=None, blank=True, null=True) # noqa
    amount_web_dev = MoneyField(max_digits=10, decimal_places=2, default_currency='USD', default=None, blank=True, null=True) # noqa

    hubspot_deal_id_seo = models.BigIntegerField(default=None, blank=True, null=True)
    hubspot_deal_id_paid_media = models.BigIntegerField(default=None, blank=True, null=True)
    hubspot_deal_id_cro = models.BigIntegerField(default=None, blank=True, null=True)
    hubspot_deal_id_web_dev = models.BigIntegerField(default=None, blank=True, null=True)

    ghl_opportunity_id = models.CharField(max_length=255, blank=True, null=True)
    ghl_pipeline_id = models.CharField(max_length=255, blank=True, null=True)

    address = models.TextField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, default=None, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    due_date = models.DateTimeField(null=True, default=None, blank=True)
    slug = models.SlugField(max_length=32, blank=True, unique=True)
    rejection_reason = models.TextField(max_length=2000, blank=True, null=True)
    hubspot_deal_id = models.BigIntegerField(default=None, blank=True, null=True)
    hubspot_2_days_notification_sent_at = models.DateTimeField(null=True, default=None, blank=True)
    hubspot_7_days_notification_sent_at = models.DateTimeField(null=True, default=None, blank=True)
    hubspot_30_days_notification_sent_at = models.DateTimeField(null=True, default=None, blank=True)
    traceback = models.TextField(blank=True, null=True)
    bill_payment_tracking_id = models.CharField(null=True, blank=True, max_length=100)
    credits_bought = models.IntegerField(null=True, blank=True)
    paid_via = models.CharField(choices=PAID_VIA_CHOICES, max_length=55, null=True, blank=True)
    source = models.CharField(choices=INVOICE_SOURCE, max_length=55, default='API')

    email_for_payment_reminders = models.EmailField(max_length=255, default=None, null=True, blank=True)
    last_email_sent_at = models.DateTimeField(null=True, default=None, blank=True)
    whitelabel_subscription_increase = MoneyField(
        max_digits=10, decimal_places=2, default_currency='USD',
        default=None, blank=True, null=True
    )
    base_plan_amount = MoneyField(
        max_digits=10, decimal_places=2, default_currency='USD',
        default=None, blank=True, null=True
    )
    top_up_amount = MoneyField(
        max_digits=10, decimal_places=2, default_currency='USD',
        default=None, blank=True, null=True
    )
    
    email_frequency = models.IntegerField(choices=EMAIL_FREQUENCY_CHOICES, default=None, null=True, blank=True)
    internal_notes = models.TextField(blank=True)

    current_env = JSONField(null=True, blank=True, default=dict)

    # Field for Refund status
    refunded_amount = MoneyField(max_digits=10, decimal_places=2, default_currency='USD',  default=None, blank=True, null=True) # noqa
    refunded_at = models.DateTimeField(null=True, blank=True, default=None)
    refund_reason = models.CharField(max_length=1024, choices=REFUND_REASON_CHOICES, null=True, blank=True)

    objects = InvoiceQuerySet.as_manager()

    def __str__(self):
        customer = self.get_customer()
        return 'Invoice for %s, %s: #%s, amount: %s' % (
            customer.company_name if customer else '',
            self.type,
            self.get_order_or_plan_id(),
            self.amount
        )

    @property
    def total_amount(self):
        return self.amount

    @property
    def description(self):
        if self.order:
            return self.order.description

    @property
    def public_unique_id(self):
        return self.slug

    @property
    def card_last_4_digits(self):
        if self.payment_method:
            return self.payment_method.last4

    @property
    def hubspot_deals_url(self):
        HUBSPOT_CONTACTS_ID = 7038850
        BASE_URL = 'https://app.hubspot.com/contacts/{}/deals/{}'
        urls = {}
        for business_line in self.BUSINESS_LINES.keys():
            hubspot_deal_id = getattr(self, f'hubspot_deal_id_{business_line}', None)
            if hubspot_deal_id:
                urls[hubspot_deal_id] = BASE_URL.format(HUBSPOT_CONTACTS_ID, hubspot_deal_id)
        return urls

    @classmethod
    def get_or_none(cls, slug):
        try:
            return cls.objects.get(slug=slug)
        except cls.DoesNotExist:
            return None

    @property
    def error_message(self):
        error_message = None
        try:
            error_message = (
                f"[{error['code']}] {error['message']}"
                if self.traceback and (error := json.loads(self.traceback))
                else ''
            )
        except TypeError:
            pass

        return error_message

    @property
    def get_status_message(self):
        if self.status == Invoice.FAILED:
            return 'This invoice has been failed.'
        elif self.status == Invoice.PAID:
            return 'This invoice has been paid.'
        elif self.status == Invoice.REJECTED:
            return 'This invoice has been rejected.'
        elif self.status == Invoice.REFUNDED:
            return 'This invoice has been refunded.'
        elif self.status == Invoice.SCHEDULED:
            return 'This invoice has been scheduled.'
        elif self.status == Invoice.CANCELED:
            return 'This invoice has been canceled.'
        elif self.status == Invoice.PENDING:
            return 'This invoice is pending.'
        elif self.status == Invoice.ERROR:
            return 'There was an error processing this invoice.'

    def charge(self, payment_method=None, charge_via_credits=False):
        if charge_via_credits:
            charge_func = self.charge_with_credits
            params = {}

        else:
            payment_method = payment_method if payment_method else self.payment_method
            params = {'payment_method': payment_method}
            charge_func = getattr(self, f"charge_with_{payment_method.source.replace('.', '_')}")
        self.current_env = {
            'SENTINEL_REDIS_HOSTS': settings.SENTINEL_REDIS_HOSTS,
            'ROOT_URLCONF': settings.ROOT_URLCONF,
            'PROTOCOL': settings.PROTOCOL,
            'HOST': settings.HOST,
            'GOOGLE_SERP_SERVICE_URL': settings.SERVICES.get('GOOGLE_SERP').get('URL')
        }
        self.save(update_fields=['current_env'])
        return charge_func(**params)

    def send_payment_failed_email(self):
        customer = self.customer
        if not customer or not customer.email_address:
            logger.warning(f'[send_payment_failed_email] Customer not found for invoice: {self.id}')
            return
        pm = self.payment_method
        context = {
            'company_name': customer.company_name or '',
            'card_number': pm and pm.last4 or '',
            'date': timezone.now().strftime("%d %B, %Y"),
            **settings.SOCIAL_MEDIA_LINKS,
            'customer': customer,
        }
        template_name = 'customer/account/email/software_subscriptions_failure.html'
        mailer = BaseMailer(
            subject='Subscription Charge Failure',
            recipients=[customer.email_address],
            html_template=template_name,
            sender=customer.sales_from_email,
            context=context
        )
        mailer.send()

    def subscription_already_charged_for_current_period(self, payment_method):
        customer = self.get_customer()
        stripe.api_key = get_stripe_api_key(customer)

        customer_plan = customer.customerplan

        duplicate_prevention_days_thresh_hold = 7

        # Fetch all payment intents for the customer's Stripe ID
        intents = stripe.PaymentIntent.list(customer=payment_method.stripe_customer_id)

        # Filter successful payment intents associated with a subscription plan
        intents = [
            intent for intent in intents
            if (
                    intent['metadata'].get('plan_id')
                    and intent['metadata'].get('type') == 'customer_plan'
                    and intent['status'] == 'succeeded'
                    and intent['amount'] != 100
            )
        ]

        # Sort intents by creation time (oldest to newest)
        intents = sorted(intents, key=lambda x: x["created"])

        # If there are any successful payment intents
        if intents:
            # Get the timestamp of the most recent successful payment intent
            last_payment_time = datetime.fromtimestamp(intents[-1]['created'])

            # Check if the most recent payment was within the current duplicate thresh hold
            days_diff = (datetime.utcnow() - last_payment_time).days
            if days_diff < duplicate_prevention_days_thresh_hold:
                base_url = settings.STAFF_APP_URL
                path = reverse(
                    'admin:invoice_invoice_change',
                    args=(self.id,),
                    urlconf=settings.SUBDOMAIN_URLCONFS['staff']
                )
                invoice_admin_url = f'{base_url}{path}'
                message = (
                        f'[{self.customer}] <{invoice_admin_url}|Invoice #*{self.id}*>, charging was skipped! @Arslan\n'
                        f'Days diff from last present charge: `{days_diff}`\n' +
                        f'Stripe Last Payment Date: `{str(last_payment_time)}`\n' +
                        f'QP last paid at: `{str(customer_plan.last_paid_at)}`\n'
                )
                logger.info(message)

                # 3) Send the message to Slack
                slack_utils.send_message(
                    channels=[slack_utils.Slack.CHANNEL_SUBSCRIPTION_CHARGE],
                    message=message
                )
                return True, intents[-1]  # Skip payment, return the latest intent

        # No payment found or outside the subscription period
        return False, {}

    def charge_with_stripe(self, payment_method):
        assert payment_method.stripe_customer_id, "Stripe customer ID is missing."
        assert payment_method.stripe_payment_method_id, "Stripe PM ID is missing."
        logger.info(f"[charge_with_stripe] method called for invoice: {self.id}")
        # This log fails repeatedly with `django.urls.exceptions.NoReverseMatch: 'admin' is not a registered namespace`
        # logger.info(f"[charge_with_stripe] invoice: {self.id} env settings are: {settings.__dict__}")
        customer = self.get_customer()
        customer_plan = getattr(customer, 'customerplan', None)
        self.payment_method = payment_method  # Capturing payment method
        if self.source == Invoice.SCHEDULED and self.type == 'customer_plan':
            skip_payment, intent = self.subscription_already_charged_for_current_period(payment_method)
            if skip_payment:
                self.charges.create(meta=intent)
                if payment_method:
                    self.payment_method = payment_method
                self.paid_via = Invoice.PAID_VIA_STRIPE
                self.set_status(Invoice.PAID)
                return True

        stripe.api_key = get_stripe_api_key(customer)
        amount_in_cents = int(self.amount.amount * 100)
        statement_descriptor_suffix = (
            'SEO Services'
            if self.type == Invoice.TYPE.order
            else 'SEO Software'
        )
        if self.order and self.order.pe_project:
            statement_descriptor_suffix = 'LL PE Services'

        if amount_in_cents > 0:
            try:
                if hasattr(customer, 'customerplan'):
                    if customer.customerplan.free_trial:
                        description = (
                            f"Trial - Invoice: #{self.id}."
                        )
                    elif customer.customerplan.plan:
                        if customer.customerplan.plan.name:
                            description = (
                                f"Plan [{customer.customerplan.plan.name}] Invoice #{self.id}."
                            )
                else:
                    description = (
                        f"Services Payment for Invoice #{self.id}."
                    )

                response = stripe.PaymentIntent.create(
                    amount=amount_in_cents,
                    currency=self.amount.currency,
                    customer=payment_method.stripe_customer_id,
                    payment_method=payment_method.stripe_payment_method_id,
                    description=f"{description} ({self.type})",
                    metadata={
                                "customer_id": self.customer_id,
                                "order_id": self.order_id,
                                "invoice_id": self.id,
                                "plan_id": self.plan_id,
                                "utm_source": customer.utm_source,
                                "utm_medium": customer.utm_medium,
                                "utm_campaign": customer.utm_campaign,
                                "utm_term": customer.utm_term,
                                "utm_content": customer.utm_content,
                                "onboarding_variation": customer.onboarding_variation,
                                "type": self.type
                    },
                    setup_future_usage='off_session',
                    statement_descriptor_suffix=statement_descriptor_suffix,
                    confirm=True,
                )
                self.charges.create(meta=response)
                if response['status'] == "succeeded":
                    if payment_method:
                        payment_method.last_used_at = timezone.now()
                        payment_method.save(update_fields=['last_used_at'])
                        self.payment_method = payment_method
                    self.paid_via = Invoice.PAID_VIA_STRIPE
                    self.set_status(Invoice.PAID)
                    # create_relevant_hubspot_deals_task.delay(self.id, response['charges']['data'][0]['receipt_url'])
                    return True
                else:
                    self.traceback = response
                    self.set_status(Invoice.FAILED)
                    self.send_payment_failed_email()
            except (stripe.error.CardError, stripe.error.InvalidRequestError) as exc:
                self.traceback = json.dumps({
                    'http_status': exc.http_status,
                    'code': exc.code,
                    'param': exc.param,
                    'message': exc.user_message
                }, indent=2)
                self.set_status(Invoice.FAILED)
                self.send_payment_failed_email()
            except Exception as e:
                self.traceback = e
                self.set_status(Invoice.FAILED)
                self.send_payment_failed_email()
                raise
        else:
            if payment_method:
                self.payment_method = payment_method
            self.set_status(Invoice.PAID)
            return True

        return False

    @classmethod
    def bulk_update_payment_intent_metadata(cls, cycle_size=100):
        """
        Updates metadata of Stripe PaymentIntents in bulk with UTM fields for each customer.

        :param cycle_size: Number of PaymentIntents to update per cycle (default is 100).
        """
        starting_after = None

        while True:
            payment_intents = stripe.PaymentIntent.list(
                limit=cycle_size,
                starting_after=starting_after,
            )

            if not payment_intents['data']:
                break

            invoice_ids = {pi['metadata'].get('invoice_id') for pi in payment_intents['data'] if
                           pi['metadata'].get('invoice_id')}
            invoices = cls.objects.filter(id__in=invoice_ids)
            invoice_map = {invoice.id: invoice for invoice in invoices}

            for payment_intent in payment_intents['data']:
                invoice_id = payment_intent['metadata'].get('invoice_id')
                invoice = invoice_map.get(invoice_id)

                if invoice:
                    customer = invoice.get_customer()
                    stripe.api_key = get_stripe_api_key(customer)

                    updated_metadata = payment_intent['metadata']
                    updated_metadata.update({
                        "utm_source": customer.utm_source,
                        "utm_medium": customer.utm_medium,
                        "utm_campaign": customer.utm_campaign,
                        "utm_term": customer.utm_term,
                        "utm_content": customer.utm_content,
                        "onboarding_variation": customer.onboarding_variation
                    })

                    try:
                        stripe.PaymentIntent.modify(
                            payment_intent['id'],
                            metadata=updated_metadata
                        )
                        logger.info(
                            f"Updated PaymentIntent {payment_intent['id']}"
                            f" for customer {customer.id} with UTM fields.")

                    except Exception as e:
                        logger.error(
                            f"Failed to update PaymentIntent"
                            f" {payment_intent['id']} for customer {customer.id}: {str(e)}")

            if payment_intents['has_more']:
                starting_after = payment_intents['data'][-1]['id']
            else:
                break

    def charge_with_bill_com(self, payment_method):
        assert payment_method.bill_customer_id, "Bill.com customer ID is missing."
        assert payment_method.bill_bankaccount_id, "Bill.com bank account ID is missing."

        self.payment_method = payment_method  # Capturing payment method
        if self.amount.amount > 0:
            api = BillAPIClient()
            try:
                invoice = api.get_or_create_invoice(
                    customer_id=payment_method.bill_customer_id,
                    invoice_number=str(self.id),
                    invoice_date=timezone.now().strftime("%Y-%m-%d"),
                    due_date=timezone.now().strftime("%Y-%m-%d"),
                    price=float(self.amount.amount),
                    description=f"invoice for QP-Invoice-id: {self.id}."
                )
                bill_invoice_id = invoice['id']
            except Exception as e:
                self.traceback = e
                self.set_status(Invoice.FAILED)
                raise

            try:
                api.set_customer_authorization(payment_method.bill_customer_id)
                response = api.charge_customer(
                    customer_id=payment_method.bill_customer_id,
                    payment_type=constans.PAYMENT_TYPE_ACH,
                    payment_account_id=payment_method.bill_bankaccount_id,
                    invoice_pays=[{"invoiceId": bill_invoice_id, "amount": float(self.amount.amount)}]
                )
                self.charges.create(meta=response)
                if response['chargedReceivedPay']['status'] == constans.PAYMENT_STATUS_SCHEDULED:
                    payment_method.last_used_at = timezone.now()
                    payment_method.save(update_fields=['last_used_at'])
                    self.payment_method = payment_method
                    self.bill_payment_tracking_id = response["chargedReceivedPay"]["id"]
                    self.set_status(Invoice.SCHEDULED)
                    create_relevant_hubspot_deals_task.delay(self.id, response["chargedReceivedPay"]["id"])
                    return True
            except Exception as e:
                self.traceback = e
                self.set_status(Invoice.FAILED)
                raise
        else:
            if payment_method:
                self.payment_method = payment_method
            self.paid_via = Invoice.PAID_VIA_BILL
            self.set_status(Invoice.PAID)
            return True

    def charge_with_credits(self):
        customer = self.get_customer()
        if customer.current_credits >= self.amount.amount:
            customer.current_credits -= self.amount.amount
            customer.save(update_fields=['current_credits'])
            self.paid_via = Invoice.PAID_VIA_CREDITS
            self.set_status(Invoice.PAID)
            return True
        self.traceback = json.dumps({
            'code': 'insufficient_credits',
            'message': "Not enough credits to pay this invoice."
        }, indent=2)
        self.set_status(Invoice.FAILED)
        return False

    def get_customer(self):
        if self.type == Invoice.TYPE.order and self.order:
            return self.order.customer
        return self.customer

    def get_order_or_plan_id(self):
        if self.type == Invoice.TYPE.order and self.order:
            return self.order.id
        elif self.plan:
            return self.plan.id

    def get_absolute_url_for_customer(self):
        customer = self.get_customer()
        if not customer:
            return ''
        return urljoin(customer.customer_app_hostname,
                       reverse('account:invoices:pay',
                               urlconf=settings.SUBDOMAIN_URLCONFS['dashboard'],
                               kwargs={'slug': self.slug})
                       )

    def get_absolute_url(self):
        return urljoin(settings.CUSTOMER_APP_HOSTNAME,
                       reverse('account:invoices:pay',
                               urlconf=settings.SUBDOMAIN_URLCONFS['dashboard'],
                               kwargs={'slug': self.slug})
                       )

    def get_absolute_qp_url(self):
        base_url = settings.STAFF_APP_URL
        path = reverse(
            'admin:invoice_invoice_change',
            args=(self.id,),
            urlconf=settings.SUBDOMAIN_URLCONFS['staff']
        )
        return f'{base_url}{path}'

    def set_status(self, status):
        status_changed = self.status != status

        self.status = status
        if status == Invoice.PAID:
            if self.payment_method and self.amount:
                self.payment_method.clear_failed_attempts()
            self.paid_at = timezone.now()
            if self.order:
                self.order.update_campaign_dates()
        elif status == Invoice.FAILED:
            if self.payment_method:
                self.payment_method.increment_attempts_and_deactivate_if_needed()
        self.save()

        if status_changed:
            if self.status == Invoice.PAID:
                self.send_invoice_paid_notification()
            elif self.status == Invoice.FAILED:
                self.send_charge_failed_notification()

    def set_slug(self):
        self.slug = uuid.uuid4().hex

    def send_invoice_paid_notification(self):
        if self.extra_information != 'Validating payment method by charge it for 1$.':
            try:
                self.do_send_invoice_paid_notification()
            except Exception:
                logger.exception(f'Unable to send notification [send_invoice_paid_notification], invoice_id: {self.id}')

    def send_charge_failed_notification(self):
        if self.status != Invoice.FAILED:
            logger.warning(
                f'Invoice #{self.id} charge is not failed, current status: {self.status}'
            )
            return

        channel = slack_utils.Slack.CHANNEL_SUBSCRIPTION_CHARGE
        alert_emoji = ':alertsiren:'
        invoice_link = self.get_absolute_qp_url()
        customer = self.get_customer()
        failed_attempts = self.payment_method.failed_attempts if self.payment_method else " - "

        message = (
            f'!! {alert_emoji} '
            f'[{customer}] <{invoice_link}|Invoice #*{self.id}*>, charging _{self.amount}_ has failed! '
            f'{alert_emoji} !!\n'
            f'Payment Method: `{self.payment_method}`\n'
            f'Source: `{self.source}`\n'
            f'Reason: `{self.error_message}`\n'
            f'Failed Attempts: `{failed_attempts}`\n'
            f'Invoice Description: `{self.extra_information}`\n'
        )
        slack_utils.send_message(
            channels=[channel],
            message=message
        )

    def send_charge_refund_notification(self, amount):
        amount = "{:,.2f}".format(int(amount) / 100)
        customer = self.get_customer()
        message = (
            f'!! :alertsiren: '
            f'[{customer}] <{self.get_absolute_qp_url()}|Invoice #*{self.id}*>, charging _{amount}_ has refunded! '
            f':alertsiren: !!\n'
            f'Payment Method: `{self.payment_method}`\n'
            f'Invoice Description: `{self.extra_information}`\n'
        )
        slack_utils.send_message(
            channels=[slack_utils.Slack.CHANNEL_SUBSCRIPTION_CHARGE],
            message=message
        )

    def refund_invoice(self, customer=None, charge=None):
        customer = customer or self.customer
        charge = charge or self.charges.latest('id') if self.charges.exists() else None
        amount_in_cents = self.total_amount * 100
        payment_intent = charge.meta.get('id')
        stripe.api_key = get_stripe_api_key(customer)
        response = stripe.Refund.create(
            payment_intent=payment_intent,
            amount=int(amount_in_cents.amount)
        )
        self.set_status(Invoice.REFUNDED)
        self.charges.create(meta=response)

    def send_quota_top_up_notification(
            self,
            success: bool = True,
            is_premium: bool = False,
            message='AI Quota Top Up'
    ):
        customer = self.get_customer()
        emoji = slack_utils.get_success_emoji() if success else ':alertsiren:'
        term = 'a success' if success else 'a failure'
        premium = 'Premium ' if is_premium else ''
        message = (
            f'{premium}{message} -> {emoji} '
            f'[{customer}] <{self.get_absolute_qp_url()}|Invoice #*{self.id}*>, charging _{self.amount}_ was {term}!\n'
            f'Payment Method: `{self.payment_method}`\n' +
            (f'Reason: {self.error_message}' if not success else '') +
            f'\nInvoice Description: `{self.extra_information}`\n'
        )
        slack_utils.send_message(
            channels=[slack_utils.Slack.CHANNEL_SUBSCRIPTION_CHARGE],
            message=message
        )

    def send_aggregator_netword_submission_notification(self, success: bool = True):
        customer = self.get_customer()
        emoji = slack_utils.get_success_emoji() if success else ':alertsiren:'
        term = 'a success' if success else 'a failure'
        message = (
            f'Aggregator Network Submission {emoji} '
            f'[{customer}] <{self.get_absolute_qp_url()}|Invoice #*{self.id}*>, charging _{self.amount}_ was {term}!\n'
            f'Payment Method: `{self.payment_method}`\n' +
            (f'Reason: {self.error_message}' if not success else '') +
            f'\nInvoice Description: `{self.extra_information}`\n'
        )
        slack_utils.send_message(
            channels=[slack_utils.Slack.CHANNEL_SUBSCRIPTION_CHARGE],
            message=message
        )

    def send_client_bulk_placement_upload_via_csv_notification(self, success: bool = True):
        customer = self.get_customer()
        emoji = slack_utils.get_success_emoji() if success else ':alertsiren:'
        term = 'a success' if success else 'a failure'
        message = (
            f'Client Bulk Placement Upload via CSV -> {emoji} '
            f'[{customer}] <{self.get_absolute_qp_url()}|Invoice #*{self.id}*>, charging _{self.amount}_ was {term}!\n'
            f'Payment Method: `{self.payment_method}`\n' +
            (f'Reason: {self.error_message}' if not success else '') +
            f'\nInvoice Description: `{self.extra_information}`\n'
        )
        slack_utils.send_message(
            channels=[slack_utils.Slack.CHANNEL_SUBSCRIPTION_CHARGE],
            message=message
        )

    def send_validation_charge_notification(self):
        customer = self.get_customer()
        invoice_link = self.get_absolute_qp_url()
        customer_link = get_admin_change_url(customer)
        message = (
            f'Card Validation was successful for Customer <{customer_link}|{customer.company_name}>. \n'
            f'Invoice Description: `{self.extra_information}`\n'
            f'<{invoice_link}|Invoice #*{self.id}*>, _{self.amount}_ {slack_utils.get_success_emoji()}'
        )
        slack_utils.send_message(
            channels=[slack_utils.Slack.CHANNEL_SUBSCRIPTION_CHARGE],
            message=message
        )

    def do_send_invoice_paid_notification(self):
        if self.status != Invoice.PAID:
            logger.warning(
                f'Invoice #{self.id} is not paid, current status: {self.status}'
            )
            return

        if self.is_validation_charge:
            self.send_validation_charge_notification()
            return

        if getattr(self.amount, 'amount', 0) == 0:
            return

        if self.type == Invoice.TYPE.order:
            channel = slack_utils.Slack.CHANNEL_ORDER_STATUSES
            placements_messages = [
                f'{x.target_landing_page}: {x.target_anchor_text}'
                for x in self.order.placements.all()
            ]
            placements_part = '\n'.join(placements_messages)
            message = (
                f'Invoice #*{self.id}*, _{self.amount}_ has just paid! {slack_utils.get_success_emoji()} \n'
                f'Order #*{self.order.id}*, _{self.order.customer.company_name}_ \n\n'
                f'Placements:\n'
                f'{placements_part} \n'
                f'SOURCE: `{self.source}`\n'
            )
        else:
            channel = slack_utils.Slack.CHANNEL_SUBSCRIPTION_CHARGE
            invoice_link = self.get_absolute_qp_url()
            subscription = self.customer.customerplan if hasattr(self.customer, 'customerplan') else None
            if subscription:
                plan, plan_link, text = subscription, subscription.get_absolute_qp_url(), 'CustomerPlan'
            else:
                plan, plan_link, text = self.plan, self.plan.get_absolute_qp_url(), 'Plan'

            message = (
                f'<{invoice_link}|Invoice #*{self.id}*>, _{self.amount}_ has just paid! '
                f'{slack_utils.get_success_emoji()} \n'
                f'<{plan_link}|{text} #*{plan.id}*>, _{self.customer.company_name}_ \n'
                f'Was a *Free Trial*: {"Yes" if subscription.free_trial else "No"}\n'
                f'SOURCE: `{self.source}`\n'
            )
            prev_plan = subscription.prev_plan
            if prev_plan:
                message += (f'Transition: *{prev_plan.name}* =>'
                            f' *{subscription.plan.name}*\n')
            else:
                message += f'Transition: *Free* => *{subscription.plan.name}*\n'
        message += f'Invoice Description: `{self.extra_information}`\n'
        slack_utils.send_message(
            channels=[channel],
            message=message
        )

    def send_invoice_to_customer(self, email=None):
        customer = self.get_customer()
        if customer:
            invoice_url = f'{customer.customer_dashboard_url}/billing?{urlencode({"activateTab": self.type})}'
            subject = f"You have a pending invoice #{self.id}"
            delta = timezone.now() - (self.due_date or self.created_at)
            due_date = self.due_date or self.created_at
            context = get_invoice_context(self, customer)
            temp_context = {
                'header': 'Invoice Reminder',
                'invoice': self.id,
                'amount': self.amount,
                'customer': customer.company_name,
                'due_date': due_date.date(),
                'delta': delta.days,
                'email': email,
                'billing_url': invoice_url,
                'address': context.get('address'),
                'created_at': self.created_at.date(),

            }

            customer_user_account = customer.customer_user_account
            if customer_user_account:
                context.update(get_invoice_extra_context(customer_user_account))
                temp_context['logo'] = context.get('logo')
            context['billing_url'] = invoice_url
            pdf = render_invoice_as_pdf(context, settings.STATIC_URL)
            attachment_tuple = (f'customer-invoice-{self.id}.pdf', pdf.write_pdf(), 'application/pdf')
            template = 'email/due_invoices_notification.html'
            html_content = render_to_string(template, temp_context)
            cc = ['accountspayable@test.io']
            bcc = [customer.account_manager_user.email] if customer.account_manager_user else []
            if not email:
                email = customer.email_address
            send_invoice_to_customer(
                email, subject, html_content,
                attachment_tuple, from_email=customer.sales_from_email, cc=cc, bcc=bcc
            )

    def create_relevant_hubspot_deals(self, receipt_url: str = None):
        """
        Method used to sync or create 4 deals, each for SEO, Web Dev, CRO or Paid Media.
        If the amount for none of the values exist - create a single overall deal
        """
        existing_business_lines = [
            label for label, value in self.BUSINESS_LINES.items() if getattr(self, f'amount_{label}')
        ]
        if not existing_business_lines:
            self.sync_with_hubspot_deal(receipt_url=receipt_url)
        else:
            for business_line in existing_business_lines:
                self.sync_with_hubspot_deal(receipt_url=receipt_url, business_line=business_line)

    def sync_with_hubspot_deal(self, receipt_url: str = None, hubspot_deal_id: int = None, business_line: str = None):
        if not self.amount or self.amount.amount <= 0:
            logger.info(f'[sync_with_hubspot_deal] Invoice #{self.id} has no amount, skipping')
            return
        if not business_line and self.order:
            business_line = 'seo'
        deal_id_variable = f'hubspot_deal_id{f"_{business_line}" if business_line else ""}'
        amount_variable = f'amount{f"_{business_line}" if business_line else ""}'

        if not getattr(self, amount_variable):
            setattr(self, amount_variable, self.amount)
            logger.info(f'[sync_with_hubspot_deal] amount_variable #{amount_variable}, amount #{self.amount}')
        if not getattr(self, deal_id_variable):
            setattr(self, deal_id_variable, self.hubspot_deal_id)
            logger.info(f'[sync_with_hubspot_deal] deal_id_variable #{deal_id_variable}, hubspot_deal_id #{self.hubspot_deal_id}') # noqa
        api = APIClient()
        customer = self.get_customer()
        if customer and customer.should_create_hubspot_deal:
            logger.info(f'[sync_with_hubspot_deal] customer #{customer.id}, should_create_hubspot_deal #{customer.should_create_hubspot_deal}') # noqa

            def order_description(order):
                description = ''
                if order.placements.count():
                    description = f"{order.placements.count()} links, "
                if order.onsitecontent.count():
                    description += f"{order.onsitecontent.count()} onsite content"
                return description
            if hubspot_deal_id:
                setattr(self, deal_id_variable, hubspot_deal_id)
            deal_name = deal_stage = pipeline = None
            if getattr(self, deal_id_variable):
                deal = api.get_deal(getattr(self, deal_id_variable))
                if deal:
                    deal_name = deal['properties'].get('dealname', {}).get('value')
                    pipeline = str(deal['properties'].get('pipeline', {}).get('value'))
                    logger.info(f'[sync_with_hubspot_deal] deal_name #{deal_name}, pipeline #{pipeline}')
            else:
                deal = api.search_deal_by_qp_id(
                    invoice_id=self.id,
                    order_id=self.order_id,
                    business_line=self.BUSINESS_LINES.get(business_line)
                )
                if deal:
                    setattr(self, deal_id_variable, deal['id'])
                    self.save(update_fields=[deal_id_variable])
                    deal_name = deal['properties'].get('dealname')
                    pipeline = str(deal['properties'].get('pipeline'))
                    logger.info(f'[sync_with_hubspot_deal] deal_name #{deal_name}, pipeline #{pipeline}, deal_id_variable #{deal_id_variable}') # noqa

            DEALSTAGE_WON = "closedwon"
            DEALSTAGE_INVOICE_SENT = '1861592'
            SALES_PIPELINE = 'default'
            CSM_DEALSTAGE_INVOICED = '45411091'
            CSM_DEALSTAGE_WON = '45411092'
            CSM_PIPELINE = '18041401'
            if not deal:
                if self.order or business_line == 'seo':
                    pipeline = CSM_PIPELINE
                else:
                    pipeline = SALES_PIPELINE
                logger.info(f'[sync_with_hubspot_deal]  pipeline #{pipeline}')
            if pipeline == CSM_PIPELINE:
                deal_stage = CSM_DEALSTAGE_WON if self.status in [self.PAID, self.SCHEDULED] else CSM_DEALSTAGE_INVOICED
            elif pipeline == SALES_PIPELINE:
                deal_stage = DEALSTAGE_WON if self.status in [self.PAID, self.SCHEDULED] else DEALSTAGE_INVOICE_SENT
            payment_method = self.payment_method and self.payment_method.source.capitalize() or ''
            logger.info(f'[sync_with_hubspot_deal]  pipeline #{pipeline}, payment_method #{payment_method} ')
            if self.order and not payment_method:
                payment_method = 'Stripe'
            hubspot_deal_info = customer.hubspot_deal_info
            business_line = hubspot_deal_info.get('businessLine') or business_line
            params = {
                "hs_owner_id": customer.am_hubspot_owner_id,
                "hs_account_manager": customer.am_hubspot_full_name,
                "strategist": customer.strategist_hubspot_owner_id,
                "hs_company_id": customer.hubspot_company_id,
                "cost": getattr(self, amount_variable).amount,
                "deal_name": deal_name or self.extra_information or f"{customer.company_name}",
                "deal_stage": deal_stage,
                "description": order_description(self.order) if self.order else self.plan.name if self.plan else '',
                "payment_method": hubspot_deal_info.get('paymentMethod') or payment_method,
                "transaction_url": receipt_url if receipt_url else self.get_transaction_url(),
                "deal_type": "Software Sale" if self.plan else None,
                "type_of_deal": hubspot_deal_info.get('typeOfDeal') or "Software" if self.plan else None,
                "pipeline": pipeline,
                "order_id": self.order_id,
                "invoice_id": self.id,
                "hs_contact_id": customer.hubspot_contact_id,
                "services": hubspot_deal_info.get('services'),
                "brand": hubspot_deal_info.get('brand'),
                "contract_stage": hubspot_deal_info.get('contractStage'),
                "contract_length": hubspot_deal_info.get('contractLength'),
                "managed_by_strategist": hubspot_deal_info.get('managedByStrategist'),
                **({"business_line": self.BUSINESS_LINES.get(business_line)} if business_line else {})
            }
            if self.type == Invoice.TYPE.addon:
                params['strategist'] = params['hs_owner_id'] = 480097596  # CJ Weston
            response = api.create_or_update_deal(getattr(self, deal_id_variable), **params)
            if response.get('dealId'):
                setattr(self, deal_id_variable, response.get('dealId'))
                self.save(update_fields=[deal_id_variable, amount_variable])
                if self.order:
                    setattr(self.order, deal_id_variable, getattr(self, deal_id_variable))
                    self.order.save(update_fields=[deal_id_variable])
                    logger.info(f'update deal_id_variable of Order# {self.order.id} ')
                from core.customer.celery_tasks import send_missing_hubspot_company_notification
                send_missing_hubspot_company_notification.delay(getattr(self, deal_id_variable), customer.id)
            else:
                logger.error(f"Unable to get {deal_id_variable} for Invoice #{self.id}.")
        return getattr(self, deal_id_variable)

    def get_opprtunity_stage(self, pipeline):
        PIPELINES = {
            'pW1IbvWq6i3YS2Blb0Gb': {
                'won': '7b1d02ac-b15a-4edf-bc15-d2a402a5994a',
                'open': 'c4fc786f-22b1-40cc-bfbe-5e79a30306b4'
            },
            'ShLJfFpulwBhTtBXlK7f': {
                'won': '52545a94-d6d9-42b4-962e-725d826ece30',
                'open': 'b6e71d6c-54e4-4b52-a5bd-15984d976c28'
            },
            'bIgkUUDhHfr2AgUK5GOr': {
                'won': '008aa9a0-cdc9-4169-902e-9e0d853c50a9',
                'open': '008aa9a0-cdc9-4169-902e-9e0d853c50a9'
            }
        }
        if self.status in [self.PAID, self.SCHEDULED]:
            stage = PIPELINES[pipeline]['won']
        else:
            stage = PIPELINES[pipeline]['open']
        return stage

    def sync_with_ghl_opportunity(self, force=False):
        SCM_PIPELINE = 'pW1IbvWq6i3YS2Blb0Gb'
        SALES_PIPELINE = 'ShLJfFpulwBhTtBXlK7f'
        SEARCH_ATLAS_PIPELINE = 'bIgkUUDhHfr2AgUK5GOr'
        if self.ghl_pipeline_id:
            pipeline = self.ghl_pipeline_id
        elif self.order:
            pipeline = SCM_PIPELINE
        elif self.type in [Invoice.TYPE.addon, Invoice.TYPE.customer_plan]:
            pipeline = SEARCH_ATLAS_PIPELINE
        else:
            pipeline = SALES_PIPELINE
        customer = self.get_customer()
        stage = self.get_opprtunity_stage(pipeline)
        if not customer or (not customer.should_create_ghl_opportunity and not force):
            logger.warning(f'[sync_with_ghl_opportunity] Customer not found for invoice: {self.id}')
            return

        if not customer.ghl_contact_id:
            customer.push_to_ghl()
            customer.refresh_from_db()
            if not customer.ghl_contact_id:
                logger.error(f"[sync_with_ghl_opportunity] Can't create oppotrunity for invoice #{self.id}. "
                             f"content_id not found for customer #{customer.id}")
                return
        api = GHLAPIClient()
        manager = customer.account_manager_user
        assigned_to = None
        if hasattr(manager, 'vendor'):
            assigned_to = manager.vendor
        payload = {
            "status": "won" if self.status in [self.PAID, self.SCHEDULED] else "open",
            "pipelineStageId": stage,
            "pipelineId": pipeline,
            "assignedTo": assigned_to.ghl_user_id if assigned_to else '',
            "monetaryValue": self.amount.amount,
            "source": "public api",
            "contactId": customer.ghl_contact_id,
            "name": customer.contact_name or customer.company_name,
            "customFields": [
                {
                    "id": "lDEYfnWjnoqKpmPHr3ox",
                    "key": "opportunity.invoice_id",
                    "field_value": str(self.id)
                }
            ]
        }
        if self.ghl_opportunity_id:
            response = api.get_opportunity(self.ghl_opportunity_id)
            if response.status_code == 200 and (opportunity := response.json().get("opportunity")):
                pipeline = opportunity.get("pipelineId")
                stage = self.get_opprtunity_stage(pipeline)
                keys_to_del = ['contactId']
                for key in keys_to_del:
                    # these keys should not be in update opportunity payload
                    del payload[key]
                payload.update({
                    "assignedTo": opportunity.get('assignedTo'),
                    "source": opportunity.get('source'),
                    "name": opportunity.get('name'),
                })
                response = api.update_opportunity(self.ghl_opportunity_id, payload)
            else:
                response = api.create_opportunity(payload)
        else:
            response = api.create_opportunity(payload)
        if response.status_code in [200, 201] and (opportunity := response.json().get("opportunity")):
            self.ghl_opportunity_id = opportunity.get("id")
            self.ghl_pipeline_id = opportunity.get("pipelineId")
            self.save(update_fields=['ghl_opportunity_id', 'ghl_pipeline_id'])
        else:
            logger.error(f"Unable to get ghl_opportunity_id for Invoice #{self.id}.")
        return self.ghl_opportunity_id

    def populate_company_to_hubspot(self, company_id=None):
        api = APIClient()
        customer = self.get_customer()
        company_id = company_id or customer.hubspot_company_id
        if customer and customer.should_create_hubspot_deal and company_id and self.hubspot_deal_id:
            return api.update_company(self.hubspot_deal_id, company_id)

    def get_transaction_url(self):
        charge = self.charges.last()
        if self.payment_method and self.status in [self.PAID, self.SCHEDULED] and charge:
            if self.payment_method.source == CustomerPaymentMethod.Source.BILL:
                return charge.meta["chargedReceivedPay"]["id"]

            elif self.payment_method.source == CustomerPaymentMethod.Source.STRIPE and charge.meta.get('charges'):
                return charge.meta['charges']['data'][0]['receipt_url']
        return ''

    def create_order_for_the_invoice(self):
        """
        Method that creates the order associated to the Invoice
        """
        order = Order.objects.create(
            customer=self.customer,
            description=self.extra_information,
            cost=self.amount.amount,
            hubspot_deal_id=self.hubspot_deal_id,
            hubspot_deal_id_seo=self.hubspot_deal_id_seo,
            hubspot_deal_id_paid_media=self.hubspot_deal_id_paid_media,
            hubspot_deal_id_cro=self.hubspot_deal_id_cro,
            hubspot_deal_id_web_dev=self.hubspot_deal_id_web_dev
        )

        # 2) Connect the order with the invoice
        self.order = order
        self.save(update_fields=['order'])

        return order

    def create_log_entry(self, user, change_message):
        try:
            LogEntry.objects.log_action(
                        user_id=user.pk,
                        content_type_id=ContentType.objects.get_for_model(self).pk,
                        object_id=self.pk,
                        object_repr=str(self),
                        action_flag=CHANGE,
                        change_message=change_message
                    )
        except Exception as e:
            logger.error(f"Unable add log entry {str(e)}.")

    @classmethod
    def create_invoice(cls, customer, payment_method, data, source='API'):
        if 'units' in data:
            units = data['units']
            del data['units']
            extra_information = data.get('extra_information') or ''
            extra_information += f", units: {units}"
        invoice = Invoice.objects.create(
            customer=customer,
            payment_method=payment_method,
            source=source,
            should_hide_unpaid_invoice=True,
            **data
        )
        return invoice

    def set_invoice_refund_status(self, refunded_amount=0.0, refund_reason=None):
        self.refunded_at = timezone.now()
        self.refunded_amount = refunded_amount
        self.refund_reason = refund_reason
        self.save(update_fields=['refunded_at', 'refunded_amount', 'refund_reason'])


@receiver(pre_save, sender=Invoice)
def invoice_pre_save(sender, instance, *args, **kwargs):
    if not instance.id:
        instance.set_slug()
    if instance.status == Invoice.PAID and instance.order and instance.order.status == Order.STATUS_DRAFT:
        order = instance.order
        order.status = Order.STATUS_PENDING
        order.save(update_fields=['status'])

    try:
        previous_instance = sender.objects.get(pk=instance.pk)
    except sender.DoesNotExist:
        previous_instance = None

    if previous_instance and (previous_instance.status != instance.status):
        user = get_current_user_from_stack()
        if user:
            previous_instance.create_log_entry(
                        user, f'status changed from {previous_instance.status} to {instance.status}')


class Charge(models.Model):
    invoice = models.ForeignKey(Invoice, related_name='charges', on_delete=models.CASCADE)
    meta = JSONField()
