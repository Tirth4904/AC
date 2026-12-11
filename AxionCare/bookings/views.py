from datetime import datetime, timedelta
from django.shortcuts import render, redirect, get_object_or_404
from django.views.generic import View
from django.http import HttpRequest, Http404
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib import messages
from django.views.generic.base import TemplateView

from accounts.models import User
from doctors.models.general import TimeRange
from mixins.custom_mixins import PatientRequiredMixin
from .models import Booking

import razorpay
from django.conf import settings
from django.views import View
from bookings.models import Booking, Payment

class BookingView(LoginRequiredMixin, View):
    template_name = "bookings/booking.html"

    def get_week_dates(self):
        """Get the next 7 days starting from today"""
        today = datetime.now().date()
        week_dates = []
        for i in range(7):
            date = today + timedelta(days=i)
            week_dates.append(
                {
                    "date": date,
                    "day": date.strftime("%a"),
                    "day_num": date.strftime("%d"),
                    "month": date.strftime("%b"),
                    "year": date.strftime("%Y"),
                    "full_date": date.strftime("%Y-%m-%d"),
                }
            )
        return week_dates

    def get_available_slots(self, doctor, date):
        day_name = date.strftime("%A").lower()
        day_schedule = getattr(doctor, day_name, None)

        if not day_schedule:
            return []

        time_slots = []
        for time_range in day_schedule.time_range.all():
            current_time = datetime.combine(date, time_range.start)
            end_time = datetime.combine(date, time_range.end)

            while current_time < end_time:

                is_booked = doctor.appointments.filter(
                    appointment_date=date,
                    appointment_time=current_time.time(),
                    status="confirmed"
                ).exists()

                if not is_booked:
                    time_slots.append(
                        {
                            "time": current_time.time(),
                            "formatted_time": current_time.strftime("%I:%M %p"),
                        }
                    )

                current_time += timedelta(minutes=30)

        return time_slots

    def get(self, request: HttpRequest, *args, **kwargs):
        try:
            doctor = (
                User.objects.select_related("profile")
                .prefetch_related(
                    "sunday__time_range",
                    "monday__time_range",
                    "tuesday__time_range",
                    "wednesday__time_range",
                    "thursday__time_range",
                    "friday__time_range",
                    "saturday__time_range",
                    "appointments",
                )
                .get(
                    username=kwargs["username"],
                    role=User.RoleChoices.DOCTOR,
                    is_active=True,
                )
            )
        except User.DoesNotExist:
            raise Http404("Doctor not found")

        # Get week dates
        week_dates = self.get_week_dates()

        # Get available slots for each day
        schedule = {}
        for date_info in week_dates:
            date = datetime.strptime(date_info["full_date"], "%Y-%m-%d").date()
            schedule[date_info["full_date"]] = self.get_available_slots(
                doctor, date
            )

        context = {
            "doctor": doctor,
            "week_dates": week_dates,
            "schedule": schedule,
            "selected_date": request.GET.get(
                "date", week_dates[0]["full_date"]
            ),
        }

        return render(request, self.template_name, context)


class BookingCreateView(LoginRequiredMixin, View):
    template_name = "bookings/booking.html"

    def get(self, request: HttpRequest, *args, **kwargs):
        return render(request, self.template_name)

    def post(self, request, username):
        doctor = get_object_or_404(
            User, username=username, role=User.RoleChoices.DOCTOR
        )

        date = request.POST.get("selected_date")
        time = request.POST.get("selected_time")

        if not date or not time:
            messages.error(request, "Please select date and time")
            return redirect("bookings:doctor-booking-view", username=username)

        try:
            appointment_date = datetime.strptime(date, "%Y-%m-%d").date()
            appointment_time = datetime.strptime(time, "%H:%M").time()

            # ✅ CHECK: only confirmed bookings block slot
            existing_booking = Booking.objects.filter(
                doctor=doctor,
                appointment_date=appointment_date,
                appointment_time=appointment_time,
                status="confirmed"
            ).exists()

            if existing_booking:
                messages.error(request, "This time slot is already booked.")
                return redirect("bookings:doctor-booking-view", username=username)

            # ✅ CREATE PENDING BOOKING
            booking = Booking.objects.create(
                doctor=doctor,
                patient=request.user,
                appointment_date=appointment_date,
                appointment_time=appointment_time,
                status="pending"
            )

            return redirect("bookings:payment", booking_id=booking.id)

        except ValueError:
            messages.error(request, "Invalid date or time format")

        except Exception as e:
            messages.error(request, str(e))

        return redirect("bookings:doctor-booking-view", username=username)


class BookingSuccessView(LoginRequiredMixin, TemplateView):
    template_name = "bookings/booking-success.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["booking"] = Booking.objects.get(id=kwargs["booking_id"])
        return context


class BookingInvoiceView(LoginRequiredMixin, TemplateView):
    template_name = "bookings/booking-invoice.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        booking = get_object_or_404(
            Booking.objects.select_related(
                "doctor", "doctor__profile", "patient", "patient__profile"
            ),
            id=kwargs["booking_id"],
        )

        # Ensure user can only view their own bookings
        if not (
            self.request.user == booking.patient
            or self.request.user == booking.doctor
        ):
            raise Http404("Not found")

        context["booking"] = booking
        context["issued_date"] = booking.booking_date.strftime("%d/%m/%Y")

        # Calculate invoice amounts
        consultation_fee = booking.doctor.profile.price_per_consultation
        context["subtotal"] = consultation_fee
        context["total"] = (
            consultation_fee  # Add any additional fees/discounts here
        )

        return context


class BookingListView(LoginRequiredMixin, View):
    template_name = "bookings/booking-list.html"
    
    def get(self, request: HttpRequest, *args, **kwargs):
        # Get all bookings for the logged-in user
        if request.user.role == User.RoleChoices.DOCTOR:
            bookings = Booking.objects.filter(doctor=request.user)
        else:
            bookings = Booking.objects.filter(patient=request.user)
            
        # Prefetch related data to avoid N+1 queries
        bookings = bookings.select_related(
            'doctor', 
            'doctor__profile',
            'patient', 
            'patient__profile'
        ).order_by('-appointment_date', '-appointment_time')
        
        context = {
            'bookings': bookings,
        }
        
        return render(request, self.template_name, context)

class CreatePaymentView(View):
    def get(self, request, booking_id):
        booking = Booking.objects.get(id=booking_id)

        client = razorpay.Client(auth=(
            settings.RAZORPAY_KEY_ID,
            settings.RAZORPAY_KEY_SECRET
        ))

        # ✅ CORRECT FIELD
        doctor_fee = booking.doctor.profile.price_per_consultation

        # ✅ CONVERT TO PAISA
        razorpay_amount = int(doctor_fee * 100)

        # ✅ CREATE ORDER
        order = client.order.create({
            'amount': razorpay_amount,
            'currency': 'INR',
            'payment_capture': '1'
        })

        # ✅ SAVE PAYMENT
        Payment.objects.create(
            user=request.user,
            booking=booking,
            razorpay_order_id=order['id'],
            amount=razorpay_amount
        )

        # ✅ CONTEXT
        context = {
            'booking': booking,
            'order_id': order['id'],
            'razorpay_key': settings.RAZORPAY_KEY_ID,
            'razorpay_amount': razorpay_amount,
            'display_amount': doctor_fee   # 👈 IMPORTANT
        }

        return render(request, 'bookings/payment.html', context)

class PaymentSuccessView(View):
    def get(self, request):
        return render(request, 'bookings/payment_success.html')